# Pi bridge agent

A small Python service that bridges the OpenEVSE charger to Firebase: it polls
the charger's local HTTP API, mirrors status and config into Firestore
(`status/current`, `status/config`), derives daily energy history and completed
sessions, mirrors `schedule/current` into the charger's own scheduler, sends FCM
push notifications for charger-health alerts, outages and watchdog restarts, and
applies pending
`commands/*` documents back to the charger, and restarts a charger that stops
answering (see [Watchdog](#watchdog-charger-health)). Status can also arrive
over MQTT from a broker on the LAN (see [MQTT status
source](#mqtt-status-source-issue-44)), behind a feature flag. Runs under
systemd with `Restart=always`.
See [../ARCHITECTURE.md](../ARCHITECTURE.md) for the big picture.

## Prerequisites

- Raspberry Pi OS (Bookworm) on the same LAN as the charger
- `git` and `python3-venv`: `sudo apt install git python3-venv`
- Optional, for MQTT status: `mosquitto` (broker) and `mosquitto-clients` on the
  Pi — see [MQTT status source](#mqtt-status-source-issue-44) and
  [../docs/DEPLOY.md](../docs/DEPLOY.md)

## Install

From a clone of this repo on the Pi:

```bash
cp -r private.example private     # if not already done
nano private/bridge.env           # charger IP, key path, intervals
# place the Firebase service-account key, e.g. private/service-account.json
# (Firebase Console → Project settings → Service accounts → Generate new private key)
sudo bash pi/install.sh
```

The installer syncs `pi/` and `private/` to `/opt/chelevse`, builds a venv at
`/opt/chelevse/pi/.venv`, installs the `chelevse-bridge` systemd unit, and
enables + starts it. It is idempotent — re-run it after `git pull` to update.

**No composite Firestore index is required.** The pending-commands query filters
on `status == "pending"` only (a single-field automatic index) and sorts by
`created_at` in Python, so documents without a `created_at` field are still
seen and expired normally.

## Configuration

Environment variables, read from `private/bridge.env` (see
[../private.example/bridge.env.example](../private.example/bridge.env.example));
real environment variables take precedence.

| Variable                          | Default               | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                   |
| --------------------------------- | --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CHARGER_HOST`                    | `192.168.0.145`       | Required local address with auth; otherwise the app can override the bootstrap (below)                                                                                                                                                                                                                                                                                                                                    |
| `CHARGER_USER` / `CHARGER_PASS`   | unset                 | Gateway web-admin HTTP Basic auth when `CHARGER_USER` is set. Put both in gitignored `private/bridge.env` (`chmod 600`); leave `CHARGER_USER` unset to send no configured credentials.                                                                                                                                                                                                                                    |
| `FIREBASE_SERVICE_ACCOUNT`        | —                     | Path to the service-account key (**required**; relative paths resolve from the repo root)                                                                                                                                                                                                                                                                                                                                 |
| `STATUS_INTERVAL`                 | `10`                  | Seconds between `/status` rounds without usable MQTT                                                                                                                                                                                                                                                                                                                                                                      |
| `CONFIG_INTERVAL`                 | `60`                  | Seconds between charger config polls                                                                                                                                                                                                                                                                                                                                                                                      |
| `SCHEDULE_INTERVAL`               | `60`                  | Seconds between schedule/plan polls and sync checks                                                                                                                                                                                                                                                                                                                                                                       |
| `SCHEDULE_RECONCILE_INTERVAL`     | `300`                 | Seconds between full `/schedule` reconciles even when the desired digest is unchanged                                                                                                                                                                                                                                                                                                                                     |
| `COMMAND_INTERVAL`                | `5`                   | Seconds between command polls                                                                                                                                                                                                                                                                                                                                                                                             |
| `SETTINGS_INTERVAL`               | `60`                  | Seconds between `settings/current` reads (the live charger-address refresh)                                                                                                                                                                                                                                                                                                                                               |
| `NOTIFICATIONS_INTERVAL`          | `300`                 | Seconds between charger health polls (`GET /notifications`; see [Charger health](#charger-health-issue-158))                                                                                                                                                                                                                                                                                                              |
| `WRITE_MIN_GAP_SEC`               | `30`                  | Minimum seconds between `status/current` writes (the write policy's rate-limit bound)                                                                                                                                                                                                                                                                                                                                     |
| `CHARGING_HEARTBEAT_SEC`          | `60`                  | Seconds between `status/current` heartbeat writes while charging (state 3)                                                                                                                                                                                                                                                                                                                                                |
| `HEARTBEAT_INTERVAL`              | `300`                 | Seconds between `status/current` heartbeat writes while idle                                                                                                                                                                                                                                                                                                                                                              |
| `HISTORY_FLUSH_SEC`               | `300`                 | Seconds between `history/<date>` flush writes while charging (rollover, session close and shutdown flush too)                                                                                                                                                                                                                                                                                                             |
| `RECONCILE_INTERVAL`              | `3600`                | Seconds between reconciliation passes: `history/<date>` vs the charger's `total_day`, the month's documents vs `total_month` (once per local day), and the sessions archive vs the day documents (per-day `gap_wh` verdicts) (`0` disables the loop; the first two read only — see [Day reconciliation](#day-reconciliation-issue-161) and [Sessions-archive reconciliation](#sessions-archive-reconciliation-issue-212)) |
| `WATCHDOG_ENABLED`                | `true`                | Detect and report unhealthy `/status` checks                                                                                                                                                                                                                                                                                                                                                                              |
| `WATCHDOG_FAILURES`               | `5`                   | Consecutive failed `/status` rounds before watchdog escalation                                                                                                                                                                                                                                                                                                                                                            |
| `WATCHDOG_AUTO_RESTART`           | `false`               | Allow bounded, HTTP-confirmed restart attempts                                                                                                                                                                                                                                                                                                                                                                            |
| `WATCHDOG_COOLDOWN_SEC`           | `1800`                | Minimum seconds between restart attempts; smaller values are clamped                                                                                                                                                                                                                                                                                                                                                      |
| `WATCHDOG_MAX_PER_HOUR`           | `1`                   | Maximum attempts per trailing hour; larger values are clamped                                                                                                                                                                                                                                                                                                                                                             |
| `WATCHDOG_RESTART_WHILE_CHARGING` | `false`               | Allow a restart while the last known state is charging                                                                                                                                                                                                                                                                                                                                                                    |
| `MQTT_ENABLED`                    | `false`               | Ingest status from the charger's MQTT topics (see below); HTTP stays the fallback                                                                                                                                                                                                                                                                                                                                         |
| `MQTT_HOST`                       | —                     | Broker host (required when `MQTT_ENABLED=true`)                                                                                                                                                                                                                                                                                                                                                                           |
| `MQTT_PORT`                       | `1883`                | Broker port                                                                                                                                                                                                                                                                                                                                                                                                               |
| `MQTT_USER` / `MQTT_PASS`         | unset                 | Broker credentials; keep the password in `private/bridge.env` only                                                                                                                                                                                                                                                                                                                                                        |
| `MQTT_TOPIC`                      | `chelevse`            | Base topic the charger publishes to (`mqtt_topic` in the charger config)                                                                                                                                                                                                                                                                                                                                                  |
| `MQTT_RECONCILE_SEC`              | `120`                 | Seconds between HTTP `/status` rounds while MQTT is healthy                                                                                                                                                                                                                                                                                                                                                               |
| `MQTT_CLIENT_ID`                  | `chelevse-bridge`     | MQTT client id                                                                                                                                                                                                                                                                                                                                                                                                            |
| `MQTT_ANNOUNCE_TOPIC`             | `openevse/announce/#` | Broker filter carrying the gateway's announce/Last Will (see the watchdog)                                                                                                                                                                                                                                                                                                                                                |

Bad `WATCHDOG_*` values (a non-number, `WATCHDOG_FAILURES=0`, a cooldown below
zero, a cap below 1, a non-boolean flag) stop the bridge at startup with a
message naming the variable, like the interval settings. The same applies to bad
`MQTT_*` values — a non-boolean flag, a port outside 1–65535, a
`MQTT_RECONCILE_SEC` of zero or `nan`, a blank topic, or `MQTT_ENABLED=true`
without `MQTT_HOST`.

### Charger address

With `CHARGER_USER` set, the bridge requires a valid local `CHARGER_HOST` and
builds all initial charger URLs from that address. It ignores conflicting
`settings/current.charger_host` values at startup and at runtime, logging once
per conflict rather than once per poll. To change the charger in this mode,
update the Pi's private config and redeploy. The auth probe, status polling,
and watchdog diagnostics refuse redirects. Command-confirmation `/status`
reads and other bridge endpoints retain Requests' redirect behavior, which
can send a follow-up request to another host but strips Basic auth on a
hostname change.

Without `CHARGER_USER`, the app can override the local address. At startup
the bridge reads `settings/current.charger_host` and, when it is valid, uses it
instead of `CHARGER_HOST`; it then re-reads that document every
`SETTINGS_INTERVAL` (60 s) and swaps the address live — same process, same PID,
no restart and no edit to `private/bridge.env`. Every consumer (status, config,
schedule, commands, the watchdog probe and restart) builds its next URL from
the one holder, so a swap takes effect on the very next request.

The value is one host and nothing else: an IPv4 literal or a hostname, e.g.
`192.168.1.50` or `evse.local`. At most 253 characters, only `A–Z a–z 0–9 . -`,
an alphanumeric first and last character, labels of 1–63 characters with no
leading or trailing hyphen. The pinned host and the probe accept IPv4 only in
four-part decimal form with octets 0–255 and no leading zeros. Without auth,
app-managed addresses keep the previous grammar, including legacy numeric
spellings such as `192.168.145`.
A scheme (`http://`), port (`:8080`), path, userinfo, inner space or a leading
or trailing dot/hyphen is rejected. Case is preserved as typed. The base stays
`http://<host>` — no port, no TLS, no userinfo override (credentials stay in
`private/bridge.env`).

Journal lines:

- `charger host: http://192.168.1.50 (app settings)` — the address chosen at
  startup, with its source (`environment` when the app has no value).
- `charger host: http://192.168.0.145 -> http://192.168.1.50 (app settings)` —
  a live change. Clearing is the same line with `(environment)` as the source.
- `charger host rejected: 192.168.1.50:8080 (keeping http://192.168.0.145)` — a
  stored value the grammar rejects: logged, current address kept. At startup
  the same rejection names the bootstrap it falls back to, and the bridge starts
  normally.
- `charger host: settings read failed (...); keeping http://…` — a Firestore
  read error changes nothing.

In unauthenticated mode, clearing the field in the app removes `charger_host`
from the document, and the bridge reverts to `CHARGER_HOST` on the next refresh.
Nothing reverts because the charger stopped answering: a saved
address is honoured until the owner changes it, and the charger-offline banner
in the app is the feedback path.

### One charger HTTP session

Every poll loop shares one `requests.Session` (`ChargerTransport` in
`bridge.py`), capped at two pooled sockets (`pool_connections=1`,
`pool_maxsize=2`). The ESP32 gateway is the constrained side of the link, so
the bridge holds at most two keep-alive connections instead of one per loop.
`requests.Session` is not documented as thread-safe, so every call is made
under a lock. The lock is not free: `HTTP_TIMEOUT` (2 s connect, 8 s read) is the
timeout passed to each request, and Requests applies it per socket operation
rather than as a deadline for the whole call. DNS resolution is not covered by
it, and a slow or trickling response can keep the call — and the lock — held
longer than that value, so there is no strict total-duration bound. Another
loop's charger call — including a command — waits for the lock rather than
failing; the command still applies when it lands, only its arrival is late.
Accepted because polls are low-rate. Firestore work and the notifier run
outside the lock. The config, schedule and health pollers start 3 s, 7 s and
15 s late so `/status`, `/config`, `/schedule/plan` and `/notifications` do not
hit the charger together. Polling intervals, timeouts, auth, payloads and
failure logging are unchanged.

### MQTT status source (issue #44)

With `MQTT_ENABLED=true` the bridge subscribes to `<MQTT_TOPIC>/#` and applies
status as the charger publishes it, instead of relying on a 10 s HTTP
poll — the document itself is written on the [write policy](#write-policy-issue-93)'s
cadence, not per snapshot. The flag is **off by default**; with it off nothing
below changes.

The firmware publishes one topic per value (`<base>/amp`, `<base>/state`, …)
when its EVSE poll reports a change. Topic values are handed over in their raw
units and every snapshot runs through the same `parse_status` / `apply_status`
path as an HTTP poll, so the document shape, unit conversions, history and
sessions are shared — a second source describing the same state cannot ring up
history twice or write a second session. `status/current` therefore carries
only the curated fields listed under
[What the bridge writes](#what-the-bridge-writes); the raw `/status` keys
(`comm_*`, `ipaddress`, `macaddress`, `mqtt_connected`, …) never reach it.

| Topic                     | `status/current` field | Notes                                               |
| ------------------------- | ---------------------- | --------------------------------------------------- |
| `<base>/amp`              | `amp`                  | milliamps → amps in `parse_status`                  |
| `<base>/voltage`, `power` | `voltage`, `power`     | volts; watts (the app shows kW)                     |
| `<base>/pilot`            | `pilot`                | amps                                                |
| `<base>/state`            | `state`, `state_label` | numeric EVSE state                                  |
| `<base>/vehicle`          | `vehicle`              | 1 = plugged in                                      |
| `<base>/session_energy`   | `session_energy`       | Wh                                                  |
| `<base>/session_elapsed`  | `elapsed`              | seconds (the deprecated `elapsed` topic is ignored) |
| `<base>/total_energy`     | `total_energy`         | kWh                                                 |
| `<base>/temp1`–`temp3`    | —                      | 10ths of °C; liveness only, never mapped (#159)     |
| `<base>/config_version`   | —                      | triggers one `/config` sync                         |

Everything else on the base topic (retained `config`, availability counters) is
ignored by the status path. The `temp1`–`temp3` topics arrive on the wildcard
subscription but are never mapped into a snapshot (#159): no consumer reads a
topic temperature — the health gate's `thermal.high_temp` corroboration reads
temperatures from the
`/status` parse on polls and reconciles (`parse_status` →
`LiveObservations.note_status`), never from the topics — and `status/current`
carries no temperature field. A temp delivery is still **liveness**: an idle
charger may publish nothing but a sensor change for minutes, so a temp-only
burst debounces and flushes with nothing merged, advancing the arrival
generation the outage classifier reads as proof the charger is publishing (a
temp-only publish between failed reconciles refuses an outage escalation).
A flush newer than a landed outage can clear `charger_online: false` and
wake claims without replaying cached status, advancing HTTP ordering, or
counting as a fresh heartbeat. The
retained `claim`, `limit` and `boost` documents
are **ingested as claims evidence** (#159): each delivery is decoded and handed
to the claims holder, parsed defensively (malformed → ignored), and used for
`status/claims` detail enrichment and corroboration only — never as a status
field, and never as the reason (that is `GET /claims/target`; see
[Claims reason](#claims-reason-issue-159)). The retained `schedule` event list
is not ingested: nothing consumes it (the schedule reason's rule id comes from
the schedule loop's `/schedule/plan` window), so it is ignored like any other
unmapped retained document. The
retained `override` document and `rapi/out` feed the command acknowledgements
([Commands over MQTT](#commands-over-mqtt-issue-46)); `override/set` and
`rapi/in` are our own publishes; LWT handling is #45. The retained `override`
document has one more role on the status path (#159): no status topic publishes
`manual_override`, so it is the only fact fresher than the `/status` seed there,
and the firmware rewrites it on every override change. A document that _changes_
the flag (`{"state":"disabled"}` pause and `{"state":"active",…}` hold → 1,
`{"state":"null"}` auto → 0; anything else states no fact) rides the same
debounced snapshot as a burst, so a user Stop arriving as `state 254` over MQTT
labels `stopped` immediately instead of `sleeping` until the next reconcile. A
redelivery that restates the known flag queues nothing — a retained copy is
broker-held, not the charger publishing, and must not advance the arrival
generation the outage classifier reads. The retain flag draws the same line
before the first `/status` seed: the broker's stored copy replayed on subscribe
queues nothing (and the seed carries `manual_override` anyway), while a fresh
publish — the broker clears the flag on a live forward — queues even unseeded,
so a Stop pressed after a bridge restart with the charger's HTTP wedged still
labels `stopped`.

**Cadence.** While the broker is connected **and the subscription is granted**,
`/status` is fetched once every `MQTT_RECONCILE_SEC` (120 s by default) and
merged into the snapshot. A decrease in applied HTTP `uptime` or a `vehicle`
transition from 0 to 1 can each add at most two confirmation rounds, 30 s
apart. Neither refills the other's budget. One request covers any due
confirmation rounds; when it is also the regular poll, it can still detect
new edges. An applied HTTP reply settles old edges; a fresh MQTT `vehicle`
report can settle or supersede only a plug edge (no MQTT uptime). Rechecks
spend budget even when a reply is discarded. A recheck-only request cannot
arm further rechecks or move the regular polling deadline.
Temperature-only MQTT flushes still count for outage detection, but do not
invalidate HTTP replies or replay cached fields into the status view.
A [heartbeat](#write-policy-issue-93) uses fresh, unpublished MQTT data or
waits for the next scheduled successful HTTP observation. A broker that accepts the connection and then
denies `<MQTT_TOPIC>/#` delivers nothing, which looks exactly like an idle
charger: the bridge keeps HTTP as the status source at the 10 s cadence,
logs the degraded source once (`status source: http (mqtt connected,
<topic>/# not subscribed)`) and writes `source: "http"` with
`mqtt_connected: true` to `status/health`. `/config` follows the same
subscription gate: while the subscription is granted it is fetched when
`config_version` changes (the retained value on connect counts as the first
change), **not** every 60 s; while the subscription is denied or the broker is
disconnected it is polled every 60 s instead, with the degraded edge logged once
(`config source: http (mqtt connected, <topic>/# not subscribed)`). A denied
subscribing broker therefore cannot freeze `status/config`. A _granted_ but
silent subscription can — a topic mismatch, charger-side MQTT off, or no
retained version delivers no event at all — so until a `config_version` is
observed the loop bootstraps with one HTTP `/config` straight away, resyncs
every `CONFIG_SAFETY_RESYNC_SEC` (10 min) instead of waiting on the event, and
logs `config: mqtt subscribed but no config_version observed; …` once. A failed
`/config` fetch **or write** is not lost either: the trigger is consumed and the
retry is owed with a bounded backoff (5 s, doubling to 60 s); only a _new_
`config_version` — including the retained value republished on a reconnect —
re-arms the event and retries immediately. The schedule loop is unchanged. While
the broker is disconnected — or the flag is off — the defaults are
10 s status, 60 s config, 60 s schedule.

**Merged snapshots.** A burst carries only the fields that changed, so a burst is
buffered for ~500 ms and merged into a snapshot seeded from the last `/status`
reply. The seed stays raw (the same units a `/status` reply uses), so the
parser sees the fields MQTT never publishes (`comm_sent`, `comm_success`,
`rapi_connected`) alongside the burst. A burst that only carries `amp` cannot
null `voltage`, and before the first successful `/status` seed a snapshot is a
**field update, not an observation**: its fields are merged into
`status/current` (and `total_energy` still feeds history), but the charging
state machine and sessions only run once a snapshot is
complete — it was flushed from a seeded source and carries a numeric `state`.
Completeness is a **flush-time** fact carried with the snapshot, so a seed that
lands while it waits in the queue does not promote it. Without that gate a
bridge that restarted while the charger's HTTP was wedged would read the first
`amp` update as "charging stopped". The scheduled reconcile refreshes both the seed
and the authoritative document.

**Apply queue.** Flushes are handed to the apply worker through a bounded queue
(`MQTT_PENDING_SNAPSHOTS` telemetry slots plus `MQTT_PENDING_EDGES` reserved
edge records, 36). Each entry carries its raw fields, its arrival number and its
seeded-at-flush flag, so the worker never re-reads state that has moved on.
Telemetry that repeats the queued `state` coalesces to the newest field set, so a
slow Firestore write never builds a backlog of stale snapshots; a snapshot that
_changes_ `state` is an edge, though — the start or stop of a charging session
— so it is kept in order behind the queued ones rather than
discarded, in the reserved edge capacity. Only a hostile burst of more than 32
queued transitions drops the oldest, and that loss is logged
(`mqtt snapshot backlog over capacity …`), never silent.

**Reconcile ordering.** A `/status` reply can be older than MQTT data that
arrived while the request was in flight (a stop arrives during the reconcile's
round trip). The status loop reads two counters before its GET: each MQTT apply,
and each delivered snapshot (a flush advances it before the worker applies it,
so a snapshot still queued counts too). It seeds the snapshot through the source's
compare-and-seed (`seed_if_current`), which compares that arrival counter and
merges in one critical section: a flush that lands between the check and the
merge cannot be overwritten by the older reply. A reply older than either
counter is logged as `status reconcile discarded (mqtt advanced during the poll)`
and dropped (including its seed) instead of rewinding the tracker or re-firing an
edge; it still counts as a successful poll for the watchdog. An applied reply also
records its arrival as a watermark, so a snapshot that was queued before it —
`mqtt snapshot dropped (a reconcile applied a newer view)` — is dropped when the
worker reaches it rather than replaying an older observation over a newer one.

**Liveness, fallback and outages.** Liveness is the client's connection state
_and_ a granted subscription, not message recency: an idle charger publishes
nothing for minutes and must not look dead, and a denied `<topic>/#` SUBACK is
caught by the source-selection check above rather than by silence. On top of
that, the charger's own presence comes from the broker's announce topic
(`MQTT_ANNOUNCE_TOPIC`, default `openevse/announce/#`): the firmware publishes a
retained `{"state": "connected"}` on connect and the broker publishes
`{"state": "disconnected"}` as its Last Will when the gateway drops. That is
availability evidence independent of the HTTP server, so a Last Will counts as
the gateway being unavailable even while the Pi's link to the broker stays up
(status falls back to HTTP, health says so). Each source change is logged once (`status source: mqtt (mqtt connected)` /
`status source: http (mqtt disconnected after N messages)`, `(mqtt not
connected)` when the broker was never reached, or `(mqtt connected, <topic>/#
not subscribed)` when the topics are denied, or `(mqtt connected, gateway announced
disconnected)` when only the charger is gone), written to
`status/health.source` together with the transport fields (a link that drops
while the source stays `http` is rewritten too, as is the first announcement),
and a drop resumes the 10 s HTTP cadence immediately. The broker
link's own failures are logged too — `mqtt connect refused (…)`, `mqtt connect
failed (…)`, `mqtt subscription denied (…)`, `mqtt announce subscription denied
(…)`, `mqtt disconnected (…)` — so a wrong `MQTT_PASS` or an ACL-denied
subscription is not silent. A failed HTTP
reconcile while MQTT carries status is logged as `status reconcile failed (…)`
and still counts towards the watchdog's failure streak (only a successful HTTP
poll clears it). An idle charger is silent by design, so silence plus **one**
failed poll proves nothing: that case is logged as `status reconcile failed (…);
no mqtt snapshot, outage unconfirmed` and the charger stays online.
`MQTT_OUTAGE_FAILURES` (2) consecutive failed reconciles with no MQTT snapshot in
between write `charger_online: false` and push once, and any snapshot resets the
count. That second decision is revalidated under the sink lock: the source's
arrival sequence is re-read in the same critical section as the tracker and
document writes, so a flush that lands between the "no snapshot" check and the
offline write refuses the outage — logged as
`status reconcile failed (…); mqtt snapshot arrived, outage refused` — instead of
flagging a publishing charger offline.

**Health.** `status/health` gains transport fields, written with merge semantics
so neither the watchdog's writes nor these can clobber the other:

```text
status/health  { …, source: "mqtt"|"http", mqtt_connected: bool,
                 mqtt_announced: bool|null, mqtt_last_lwt_at: timestamp|null }
```

`mqtt_connected` means the MQTT path to the charger is usable: the broker link
is up **and** the gateway has not announced `disconnected`. `mqtt_announced` is
the raw announce view (`null` until the first announcement) and
`mqtt_last_lwt_at` is when the Last Will last fired. `source` is where status
data actually comes from. A connected broker with a denied subscription (or a
silent one) therefore reads `source: "http"` with `mqtt_connected: true` — the
degraded case that is easy to miss — while a gateway that announced
`disconnected` reads `source: "http"`, `mqtt_connected: false` and
`mqtt_announced: false`. All of them are rewritten on any change, including a
link drop that leaves `source` at `http`.

**Rollback.** Set `MQTT_ENABLED=false` in the file the service actually reads —
`/opt/chelevse/private/bridge.env` — and restart. Editing this checkout's
`private/bridge.env` alone does nothing to the running service: either edit the
deployed file or `sudo bash pi/install.sh` and restart. No redeploy of code is
needed, and the startup line reads `mqtt: disabled (HTTP status polling)`.
The charger's own MQTT settings are independent: `POST /config
{"mqtt_enabled":false}` plus a gateway restart stops its publishing without
touching the bridge. The charger stores `mqtt_pass` in plain text like its other
credentials (it is redacted from `status/config`).

### Watchdog (charger health)

The status loop counts consecutive failed `/status` rounds. A transient
failure gets one fresh-connection retry after 2 s, without holding the shared
transport lock. This includes a JSON syntax error on an otherwise successful
reply. A recovered retry clears the streak. Authentication and status contract
failures (including excessive JSON nesting) count immediately; mutating
requests never get this retry.
After `WATCHDOG_FAILURES` (default 5) the watchdog writes unhealthy health and
alerts: at the default 120 s quiet MQTT cadence, allow roughly 8–10 minutes
from fault onset, depending on poll phase, or up to 50 seconds in HTTP
fallback, plus request/retry latency. `WATCHDOG_ENABLED=false`
still disables watchdog health and alerts.

`GET /status` returning HTTP 401, 403, or a locked 429 is an authentication
rejection and never triggers a restart. With `CHARGER_USER` set on the Pi, the
watchdog logs the HTTP code and configured username on entering rejection,
never the password or rejection body. It publishes `status/health.auth: rejected`
on that first rejection and sends one immediate authentication push. With
`CHARGER_USER` unset, an anonymous 401 replaces a prior credential state with `auth: disabled` and sends no
authentication push. A 404 or an invalid status payload is a contract failure,
not an authentication rejection. Integer values published directly to Firestore
must fit signed 64-bit; the watchdog's raw controller counters also allow
unsigned 64-bit values. Credentials that cannot be encoded for Basic auth are
marked `invalid` without sending a request.

1. **Opt in.** `WATCHDOG_AUTO_RESTART` defaults to `false`. If enabled and
   no guard blocks recovery, one diagnostic `GET /status` confirms HTTP is
   reachable. Fresh MQTT data, an auth/contract error, or an unreachable HTTP
   endpoint cannot justify a restart. With `http_reachable=false`, the opt-in
   path can only alert if it reaches a recovery decision; there is no MQTT
   restart. In practice `restart_evse` is the usable recovery path: the
   gateway must still serve HTTP while its controller is failing.
   `restart_gateway` can only be sent after the gateway has already answered
   a diagnostic probe, so it cannot revive a wedged HTTP endpoint.
2. **Classify.** HTTP samples decide the domain:
   `rapi_connected`/`evse_connected` false, or `comm_success` frozen while
   `comm_sent` rises, is controller-side (firmware v5.1.5 counters); otherwise
   it is gateway-side (a healthy controller behind a failing HTTP server).
   Missing fields are treated as healthy — the watchdog never invents a
   controller fault it cannot see. This stays on the HTTP replies: MQTT
   publishes no `comm_*` or `rapi_connected`.
3. **Restart.** `POST /restart` with `{"device": "gateway"}` or
   `{"device": "evse"}` through the shared session, without retry. Each
   attempt is logged, recorded in `status/health`, and spends the allowance
   and cooldown even if the POST fails.
4. **Guards.** At most one attempt in a trailing hour, at least 1800 s
   between attempts, and no restart
   while the last known state is charging unless
   `WATCHDOG_RESTART_WHILE_CHARGING=true`. A stale "charging" state keeps
   blocking, because with no successful poll there is no fresher one. The
   old cap/cooldown environment settings cannot weaken these guards.
5. **Recover.** A successful `/status` poll clears the streak and pushes
   `Charger recovered`. A restart response alone does not prove recovery.

**The Last Will as an availability input (issue #45).** The source subscribes to
`MQTT_ANNOUNCE_TOPIC` (`openevse/announce/#`, or any filter ending in `/#` — a
filter without that suffix is matched exactly), whose retained payload flips to
`{"state": "disconnected"}` when the broker's keepalive expires. A gateway that
announced `disconnected` is treated as unavailable even though our broker link
is intact: `status/health.mqtt_connected` becomes `false` (with
`mqtt_announced: false` and `mqtt_last_lwt_at`) and status falls back to the
10 s HTTP cadence. `{"state": "connected"}` clears the flag and allows
MQTT status to resume. No announcement is not a disconnect.

Pushes are edge-only: one on entering an unhealthy episode, one if it changes
to authentication rejection or an attempted recovery fails, and one on
recovery. The separate `Charger offline` push still fires on the status outage
edge.

The journal emits hourly `gateway totals` with cumulative seconds in each
status mode, HTTP requests by method and endpoint, accepted MQTT publishes by
topic, recovered retries, and watchdog decisions. For the cadence comparison,
use the [idle and charging request budget procedure](../docs/VALIDATION.md#gateway-request-budget-277).

The watchdog writes `status/health` on state entry, credential-state changes,
restart attempts, and the failed-recovery or cap push. A reason change alone
does not trigger a write. Failed writes can be retried; a failed **full**
projection waits for the next successful `/status` or escalated publish/retry
edge. A sub-threshold failure round can retry an auth-only merge but may leave
the full document stale until then:

```text
status/health  { state, reason, auth, http_ok, controller_ok, last_attempt_at,
                 attempts_last_hour, last_action, last_transport, last_result,
                 updated_at, source, mqtt_connected, mqtt_announced,
                 mqtt_last_lwt_at }
```

`state` is `healthy` or `unhealthy`; `source`/`mqtt_connected`/
`mqtt_announced`/`mqtt_last_lwt_at` are the transport fields from the MQTT
section above (present only when MQTT is configured, and merged so they survive
watchdog writes — the watchdog refreshes them on each of its own writes);
`auth` is `disabled` without a user. A configured process leaves the field
untouched until it has conclusive credential evidence: `rejected` on HTTP 401/403 or
the firmware's `429 {"msg":"locked"}`, `invalid` for locally unusable credentials
(until changed), and `ok` only after a valid `/status` HTTP 200. A refusal
publishes `status/health.auth: rejected` and pushes immediately without restarting; a valid 200
clears the push latch. A valid diagnostic response can do that without clearing
the regular poll failure streak or triggering a restart on that round.
Redirects, 404/5xx, malformed 2xx (including invalid JSON), and timeouts count
as failures but do not change credential evidence or independently replace the
published watchdog diagnosis.
`ok` does not prove that authentication is required or accepted on other routes;
`reason` is the decision's explanation (e.g. `cooldown after the last attempt
(1800s)`, or `automatic restart disabled`); `last_action` is `restart_gateway`,
`restart_evse`, `alert` (alert without an attempt) or `none` (a guard blocked
the attempt);
`last_transport` is the path the last attempt used (`"http"`, `null`
until one exists); `last_result` is the outcome of the last attempt (`HTTP 200`
/ `failed (…)`), or the explanation when no attempt has been
made. Once an attempt exists, the attempt's fields stay on record for the rest of
the process — `http_ok` and `reason` reflect the most recent watchdog write.

**When a physical power cycle may be required.** A gateway that answers
nothing over HTTP will not be restarted by the watchdog. If `http_ok` and
`mqtt_connected` both stay `false`, check the charger's power and network
before assuming a firmware problem.

**Disabling.** `WATCHDOG_ENABLED=false` stops watchdog probes, restarts, health
writes and pushes; the failure streak is not kept. Status polling, MQTT
transport health and the separate offline notification are unaffected.

### Gateway authentication compatibility probe

`CHARGER_USER` and `CHARGER_PASS` are the gateway's web-admin
`www_username`/`www_password`, not its Installer Tools/commissioning password.
If the firmware username is blank, set `CHARGER_USER=openevseadmin`; a blank
firmware web password leaves the API open. For the #156 firmware, each Basic
field must be at most 63 UTF-8 bytes, and the username must not contain a colon.
From the checkout on an installed Pi:

```bash
/opt/chelevse/pi/.venv/bin/python pi/probe_charger_auth.py
```

The checkout script reads the checkout's `private/bridge.env`; after redeploy,
the installed script at `/opt/chelevse/pi/probe_charger_auth.py` reads the installed
copy. The installed service still uses systemd's `EnvironmentFile` as the
authority; process environment values take precedence. The probe and direct
bridge fallback do not emulate systemd. Keep all settings
as simple UTF-8 `KEY=VALUE` assignments without a byte order mark (BOM), one per
physical line. Use unquoted values (only ASCII spaces, tabs, and carriage
returns are trimmed) or a single pair of matching quotes with no escapes; put
`#`/`;` comments on their own lines. A BOM at the start of any line makes the
probe stop before sending requests; direct runs warn once and skip that line.
Any non-blank, non-comment line outside that grammar makes the probe stop
before any request with a redacted line-number error. This includes invalid
keys, backslashes in values, continuations, unclosed quotes, and text after
a closing quote. Comments must not end with a backslash: the probe refuses
them with the same redacted line-number error, and direct runs warn once and
treat continued lines as comment text for LF-terminated continuations only,
like Bookworm's systemd.
Leave the `CHARGER_*` variables unexported
to test the file values. The probe uses `CHARGER_HOST`, not the app's saved
host. Both the bridge and the probe send Basic credentials as UTF-8 and
connect directly over the LAN, ignoring proxy environment variables and
`.netrc` credentials for charger requests.
The probe compares each read-only route with and without Basic credentials,
reports HTTP codes without bodies, and does not follow redirects or reuse
cookies. An invalid redirect is inconclusive for that request; other routes
still run, and the redirect target is not printed.
`401 (auth required); with credentials: HTTP 200` is evidence that
the configured Basic login works for that route. Require anonymous refusal and
authenticated success on each expected protected GET route before calling the
rollout complete. With `CHARGER_USER` unset it
still reports the anonymous leg (`200 unauthenticated`) and says the
authenticated leg was skipped, so the currently-open surface can be recorded
before a password exists. It does not probe mutations, write to Firestore, or
restart anything. See [deployment steps](../docs/DEPLOY.md#gateway-web-admin-authentication).

## What the bridge writes

Each loop is failure-isolated: a charger or Firestore error is logged as one
timestamped line and the loop carries on at its next interval.

| Loop          | Firestore document                          | Content                                                                                                                                                                                                                                                                                      |
| ------------- | ------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Status        | `status/current`                            | Curated `/status` fields on the write policy's cadence (see below). The bridge uses the snapshot’s Firestore update time as the revision of a positive charging seed.                                                                                                                        |
| Status        | `history/<date>`                            | `{kwh, hours: {"00"…"23"}, updated_at}`, accumulated from `total_energy` deltas on the [history flush](#history-flush-issue-94) cadence; `closed_at`, `closed_kwh`, `reopened`, `day_start`, and `day_end` describe meter settlement                                                         |
| Status        | `sessions/{id}`                             | `{started_at, ended_at, wh, elapsed, counter_close_wh?, intervals?}` per plug-in; a clean-stop checkpoint also has `open: true`, `writer` and `seq`. Checkpoints and closes may carry `covered_status_updates`, up to eight exact status revisions represented by the row.                   |
| Reconcile     | `history/<date>`, `history/_reconciliation` | The sessions-archive reconciler's additive disclosure fields only: `gap_wh` on a divergent day (once, on a `["gap_wh"]` field-path merge that touches nothing else) and the one-time `recon_from` marker (see [Sessions-archive reconciliation](#sessions-archive-reconciliation-issue-212)) |
| Schedule      | `status/current`                            | `schedule: {in_window, active_rule_id}` from the firmware's plan, published on change as a write-policy trigger (#95)                                                                                                                                                                        |
| Status        | `status/health`                             | Watchdog state, decision reason, probe results, the last restart attempt, and the rolling write counts (`writes_24h`, `writes_by_kind`)                                                                                                                                                      |
| Status        | `status/health`                             | `source`/`mqtt_connected`/`mqtt_announced`/`mqtt_last_lwt_at` transport fields (MQTT mode, merged)                                                                                                                                                                                           |
| Config        | `status/config`                             | `/config` object with credential fields redacted, plus `updated_at`                                                                                                                                                                                                                          |
| Notifications | `status/notifications`                      | The gateway's live advisory ring projected into the three-fact model; written only when the projection changes, ignoring each entry's moving `last_seen` (see [Charger health](#charger-health-issue-158))                                                                                   |
| Claims        | `status/claims`                             | The one authoritative "why isn't it charging?" from `GET /claims/target` (`reason`, the winning clients, evidence `detail`); written only when the content changes — `unknown` when the target is unavailable (see [Claims reason](#claims-reason-issue-159))                                |
| Schedule      | firmware                                    | `schedule/current` mirrored into the charger's event scheduler (see below)                                                                                                                                                                                                                   |
| Status        | `fcmTokens/{id}`                            | Deleted when FCM reports the token unregistered/invalid                                                                                                                                                                                                                                      |
| Commands      | `commands/{id}`                             | `status` set to `acked` or `failed` (plus `error` / `result` fields)                                                                                                                                                                                                                         |
| Commands      | `status/notifications`                      | `acks.<notification_id> = <epoch seconds>` after a 2xx `POST /notifications/ack` — a nested map merge the health poll never writes, so the two cannot clobber each other (see [Commands](#commands))                                                                                         |

`status/current` carries the curated set (`state`, `state_label`, `amp`,
`voltage`, `power`, `session_energy`, `total_energy`, `elapsed`, `vehicle`,
`pilot`, `charger_online`, `updated_at`), not the whole raw `/status` object.
The bridge adds `local_date` (the state observation's Pi-local `YYYY-MM-DD`,
from the timestamp used for History attribution). Offline and MQTT liveness
merges preserve it; it does not participate in `status/health` change detection.
No temperature field is written (#159): the per-sensor readings are parsed for
the health gate alone and dropped at the sink, and values stored by an older
bridge are simply never read again (the schema is additive).

### Write policy (issue #93)

One scheduler owns every `status/current` write; MQTT snapshots and HTTP polls
only **apply** state (tracker, history, sessions, generations — the discard
guards are unchanged). The cadence, by field kind:

- **Discrete triggers** — a snapshot-driven change of `state`, `vehicle`,
  `pilot` or `charger_online`, a session close, the active schedule window
  (#95: the schedule loop feeds it every `SCHEDULE_INTERVAL` and a _change_
  arms the trigger; an unchanged window arms nothing; publication still
  waits for the first status apply, so a window that moves before any
  observation rides that first write) — publish at the next
  scheduler opportunity (the 1 s status-loop tick under MQTT), never sooner
  than `WRITE_MIN_GAP_SEC` (30 s) after the previous write. This bound
  applies to ordinary triggers, not the documented bypasses.
- **Continuous values** — `session_energy`, `total_energy`, `elapsed`, `power`,
  `voltage` — never trigger a write. They move constantly while
  charging, so heartbeats carry them when fresh data is available, after
  `CHARGING_HEARTBEAT_SEC` (60 s) while charging or `HEARTBEAT_INTERVAL`
  (300 s) otherwise. No write ever originates from `elapsed` alone — the app
  interpolates it locally from the write anchor.
- **A heartbeat is a full curated payload, never a timestamp-only bump.** When
  due, the scheduler can publish recent MQTT data that no status write has
  used yet, or wait for the next scheduled successful HTTP poll. It never
  starts a request or republishes stale readings as a heartbeat.
  `updated_at` is the server write time for liveness; `pricing_observed_at`
  preserves the observed energy/timer anchor for live Status and History pricing.
- **A completed command forces an immediate write** bypassing both cadences
  and the rate limit: the app holds its session clock until a _status_ write
  lands, so the command document's own write is not a substitute. A failed
  command forces nothing — the app clears its held clock only when the send
  itself fails on the device, so a bridge-reported failure leaves the clock
  frozen until the next status write backed by fresh data, where it
  self-clears.
- **A changed `local_date` can bypass the gap.** The first change after a quiet
  period can publish promptly, but ordinary date-only writes are at least ten
  monotonic seconds apart (`DATE_WRITE_GAP_SEC`). Other full writes can carry
  the latest safe date sooner. A suppressed burst that returns to the published
  date costs no follow-up write. A stale date-only retry merges only
  `local_date`, without refreshing `updated_at` or advancing full status
  cadence.
- **No-op suppression:** a due trigger whose payload equals the last written
  payload (ignoring `updated_at`) writes nothing. A due heartbeat always
  writes.
- The first snapshot after start publishes (no last-written baseline).

Kept outside the policy: the offline edge (`charger_online: false`) still
writes immediately on every failed poll — it is the one write that must not
wait — while its journal line and push fire once per outage, on the edge.
`status/health` and `status/config` keep their own loops' cadences.

### History flush (issue #94)

`history/<date>` no longer writes per observation. Each positive
`total_energy` delta is attributed to the local `(day, hour)` it was observed
in and accumulated in memory; one flush writes **one masked-merge document per
pending day**, carrying `kwh` plus every touched `hours.<HH>` bucket in the
field-path merge list — a flush spanning an hour boundary is still one write,
and midnight is one write per day document. Flush points:

- **Hour rollover** — the first delta observed in a new local hour flushes the
  closed hour's energy; one extra write per boundary crossed.
- **Session close** — the charging (state 3) → not-charging edge flushes
  exactly once.
- **Every `HISTORY_FLUSH_SEC` (300 s) while charging** — 12 writes/hour while
  charging, 0 while idle. Energy that creeps in while idle (standby draw) is
  kept but waits for a rollover, session close or shutdown.
- **Shutdown** — after the SIGTERM/SIGINT stop event ends the loops, the
  bridge attempts a best-effort accumulator drain before exiting. Stops and
  restarts preserve deltas whose writes land; failed or skipped writes are
  logged and the pending energy is lost with the process. After history, the
  bridge makes one best-effort checkpoint of a measured open charging block,
  then retries pending session closes. Idle shutdown adds no checkpoint write.

A failed write keeps the accumulator and retries on the next flush point, so
energy is never dropped while the bridge is running, and every delta lands in
its observed hour — including the retry's. A hard stop or failed shutdown
drain can lose pending history. The loss is at most one flush interval while
charging with successful scheduled flushes, not with idle pending energy or
repeated flush failures.

The bridge closes a prior Pi-local `history/<date>` with a usable meter
when it has no pending kWh, no open interval starting on or before it, and
no overlapping session write pending. A charge already active at the first
complete observation after a successful seed holds dates from the observation
time minus `elapsed`, without backdating the measured interval. After the
stop, any overlapping failed write still holds the day. Pending sessions are
kept by ID and retried one per complete observation, rotating failures;
both aggregate and interval spans can hold a date. Under the same lock,
shutdown attempts meter deltas first, then outstanding session payloads
once each in oldest-first order. These writes get no SDK retry and at most
five seconds per RPC, clipped to a shared monotonic budget that reserves
the last eight seconds of the 90-second service stop window for checking
markers. Skipped session IDs are logged and remain pending for the overlap
check. Each payload is removed only if its own write succeeds.

The first ready observation (including charged-but-idle) starts catch-up
90 local dates back by default. Checks enroll up to three elapsed dates at a
time, oldest first, without skipping live gaps. An idle day needs no new
flush to close. Missing or meterless days retire until a flush lands. A
check attempts at most three marker dates, including reopens, using one-second
read and commit deadlines, no SDK retry, and 30-second per-date backoff.

The marker fields on `history/<date>` are `closed_at` (server timestamp),
`closed_kwh` (persisted `kwh`), `reopened`, `day_start` and `day_end` (UTC
timestamps for the Pi-local midnight and the next, exclusive). Marker changes
commit atomically against the day document's read version. The bridge adds
bounds only on a first close of yesterday after consecutive checks saw
yesterday and today in the same bridge process, and only if neither bound
exists. Bounds are write-once and survive reopens and re-closes. A first close
outside that observed window does not add bounds.

At startup and each Pi-local date change in either direction, the bridge
checks the current date first and sets `reopened: true` if it was marked,
even if no meter flush is due. On an apply it uses the captured observation
date (not a second local-clock sample) and runs the check before publishing
status, under the same lock. Marker I/O adds up to six seconds of configured
RPC deadlines (three reads and three commits), not counting meter/session I/O
or scheduling overhead. This can delay status, heartbeats and delivery of
observations to health. If a reopen is unresolved and the published date could
settle the affected day, the bridge immediately withdraws `local_date` by
merging null even during cooldown. An unacknowledged withdrawal is retried
while needed; advancing the observation date does not cancel it or restore an
unsafe date. The web follow-up will read status and the relevant
History days in one transaction snapshot; neither a retained payload nor
`local_date` alone authorizes settlement. Missing or null `local_date` is
provisional. A usable marker requires a day before `local_date`, valid bounds,
a `closed_at`, `abs(kwh - closed_kwh) < 1e-6`, and no active
`reopened` flag.
Reopened days and meters changed by a late flush get a fresh marker when
eligible again; unchanged closed markers, including legacy ones, keep their
timestamps. The `history closed` or `history re-closed` journal line names the date, meter
and trigger; revisions also show the old meter. This settles the **meter**,
not the session archive; late session repair can still change covered Wh and
the History adjustment without moving the marker.

The marker does not recover unflushed deltas lost to a hard kill (SIGKILL).
Normal stops drain pending history if the writes succeed. The durable
cursor/outbox (#267) will address the remaining hard-kill case.

#### Repair legacy History day bounds

Before the web follow-up switches readers, inspect historical marker coverage,
including the October residual fixtures ([validation](../docs/VALIDATION.md#history-day-close-marker-282)).
For missing bounds, verify the original meter attribution zone for the entire
approved range; do not infer it from the Pi's current configuration or include
days spanning a zone change. Example from the repository root (substitute the
verified IANA zone and dates):

```sh
pi/.venv/bin/python pi/repair_day_bounds.py 2026-10-19..2026-10-22 --tz America/Denver
```

The default dry run lists the target project, zone assumption, and proposed
UTC bounds for closed, non-reopened days in the inclusive past-date range
(at most 500 days). Verify the project, zone, range, and bounds before rerunning
the same command with `--apply`. The tool refuses the entire range if any day
already has either bound, even a partial or invalid pair. Apply writes only
`day_start` and `day_end` in one version-checked batch. On a conflict, start
with a fresh dry run; use separate ranges for eligible days around existing
bounds. Marked days with neither bound, including days first marked by
catch-up outside the observed window, remain provisional until this tool
backfills their bounds using a verified historical attribution zone. The
bridge never adds bounds to an already marked day.

### Write budget and counter (issue #96)

The bridge counts every successful Firestore write, by kind, in a
process-local counter over a rolling 24 h window: `status` (`status/current`),
`history` (`history/<day>`), `session` (`sessions/<id>`), `config`
(`status/config`), `command` (`commands/<id>`), `health` (`status/health` and
`status/notifications`), `claims` (`status/claims`) and `fcm` (token-prune
deletes — Firestore bills a delete as a write). The status loop logs the
summary once an hour (the first line right after start, proving the counter is
alive):

```
firestore writes: 319 in 24h (status=276 history=12 session=1 config=0 command=27 health=2 claims=1 fcm=0)
```

`status/health` carries the same counts as `writes_24h` and `writes_by_kind`
on its existing watchdog/transport-transition writes — the counter rides
documents that are written anyway, so it costs no writes itself. Two more
journal lines make quota trouble visible before it bites:

- `write budget warning: N writes in 24h — 50% of the free-tier quota` when
  the rolling count crosses 10,000 — once per crossing, re-armed only when
  the window rolls the count back below it.
- `firestore write quota exceeded (RESOURCE_EXHAUSTED) — writes paused until
the daily reset`, at most once per hour while writes fail with the SDK's
  `RetryError`-wrapped 429 (the direct `ResourceExhausted` form counts too).
  Without this line the failure surfaces as `RetryError: Timeout of 60.0s
exceeded, last exception: 429 Quota exceeded.` — which reads like a
  network problem, exactly how the original outage went unnoticed.

**The budget.** The project is on the free Spark plan: **20,000 document
writes/day** and **50,000 document reads/day** are hard stops. The write
policy above (#93/#94/#95) was sized for the real workload — one charger,
two vehicles, 12–14 h/day charging:

| Day                                   | status | history | idle heartbeat | session checkpoints | edges + session closes + config + commands | Total  | Share of 20k |
| ------------------------------------- | ------ | ------- | -------------- | ------------------- | ------------------------------------------ | ------ | ------------ |
| No charging                           | 0      | 0       | 288            | 0                   | ~30                                        | ~320   | 1.6 %        |
| 12 h charging (60 s heartbeat)        | 720    | 144     | 144            | ≤144                | ~50                                        | ~1,200 | 6 %          |
| 14 h charging (60 s heartbeat)        | 840    | 168     | 120            | ≤168                | ~50                                        | ~1,350 | 7 %          |
| 14 h, worst case (trigger every 30 s) | 1,680  | 168     | 120            | ≤168                | ~50                                        | ~2,190 | 11 %         |
| Pathological: 24 h charging           | 1,440  | 288     | 0              | ≤288                | ~50                                        | ~2,070 | 10 %         |

(The pre-policy burn, for reference, was ~27,000/day — 135 % of the quota,
exhausting it by early evening every day. Acceptance for #91: ≤400 on a
no-charge day, ≤1,500 typical / ≤2,200 worst case at the 12–14 h workload —
verify against the summary line and `writes_24h` after deploy.)

**Measurement (#263).** The Pi's rolling 24 h summary at 2026-12-11
03:37:42 UTC logged **1,219 total writes, `session=4`**, before periodic
checkpoints. Replaying the journal's charging edges (13.27 charging hours)
with steady growth on 10 s observations through the bridge's write counter
and an in-memory store gave `session=4` without cadence and **`session=162`**
with it. That's 158 additional writes, or about **1,377 total** if all other
categories are unchanged. A two-block 14 h control replay gave `session=168`
(166 checkpoints + 2 closes). These are pre-deploy replays, not live
post-deploy counts. Use `session=` in the hourly summary to confirm after
deploy; there is no idle checkpoint cost and no cadence setting to tune.

Two notes on why nothing else was tuned:

- **Reads are not the binding constraint.** The command poll at
  `COMMAND_INTERVAL=5` costs 17,280 reads/day of the 50,000 free; everything
  else is listeners and single reads. Raising the interval would save reads
  nobody needs and make every button press in the app feel up to 5 s slower,
  so it stays at 5 s.
- **Batching is not a saving.** Firestore bills per document written — a
  batched write of N documents costs exactly what N writes cost — so the
  only lever is writing less often, which is what the policy does. A
  separate heartbeat document would be the same: one more write plus a
  listener, for nothing.
- **The health poll adds no steady-state writes.** `status/notifications`
  (#158) is written only when its projection changes — zero on an unchanged
  charger — plus one write when the process starts and the first poll lands.
  Its 300 s `GET /notifications` costs 288 charger reads/day (a GET to the
  gateway, not a Firestore read) and one Firestore read of the stored document
  at start-up.

One deployment caveat the counter makes visible: with `MQTT_ENABLED=false`
the config loop resyncs `status/config` unconditionally every
`CONFIG_INTERVAL` (60 s) — ~1,440 writes/day on its own, dwarfing the table
above. MQTT mode (this deployment) syncs only on a `config_version` change
(~1/day); if the journal ever shows `config=` climbing on an HTTP-only
install, that loop is why.

`status/config` is replaced wholesale (not merged), so removed charger settings
disappear from the document. Credential fields are **redacted before the
write**: `pass`, `ap_pass`, `www_password`, `mqtt_pass`, `emoncms_apikey`,
`ocpp_authkey`, `tesla_access_token` and `tesla_refresh_token` are replaced with
`"***"` (never logged and never stored), because every allowlisted account can
read `status/config`. All other fields are stored as the charger sent them. The
charger's config is logged only when it changes to keep the journal quiet.

Two Tesla config fields report an absent value as `18446744073709551615`
(2^64 − 1), outside Firestore's signed 64-bit integer range; those values (and
non-finite floats) are coerced to float/`null` before the write, so a config
sync never fails on them.

### Charger health (issue #158)

The bridge polls the gateway's advisory ring every `NOTIFICATIONS_INTERVAL`
(300 s) and projects it into the sibling document `status/notifications`. The
gateway's own view cannot be stored as-is: `GET /notifications` returns every
live advisory (acked ones included), but `sticky` is a literal per-rule
constant — every counter-derived advisory (`fault.*`, `wear.*`) ships
`sticky:false` — so the bridge classifies each entry itself (`pi/health.py`):

- **`acknowledged`** — the owner muted it (`acked: true`). Wins over the other two.
- **`active`** — a live signal the bridge already polls corroborates the rule's
  own raise predicate.
- **`historical`** — a record: a counter or lifetime value, a rule with no
  exposed live signal, or a rule family whose firmware gate is still closed.

`severity` is copied from the firmware verbatim and never merged with liveness:
a cleared ground fault stays `critical` while reading as `historical`. The
firmware's `sticky` is stored as `firmware_sticky` and used for nothing else.
`first_seen`/`last_seen` are the gateway's own epoch seconds; the ring is
RAM-only (they restart at gateway boot), which is why the counter — not
`first_seen` — is the firmware's ack token for counter-backed advisories.

Corroboration (`active`) comes from observations other loops already fetch — no
extra charger GET:

| Advisories                                                     | Live proof                                                                                                                                                    | Ack token (`counter_token`)                                                                |
| -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `safety.*`                                                     | the matching `/config` boolean is `false` (`ground_check`, `relay_check`, `diode_check`, `vent_check`, `temp_check`) — never `/status.flags`, which is VFLAGS | the five booleans together, `1`/`0` in that order                                          |
| `fault.gfci_tripped` / `fault.no_ground` / `fault.stuck_relay` | controller `state` is 6 / 7 / 8                                                                                                                               | `gfcicount` / `nogndcount` / `stuckcount`                                                  |
| `thermal.high_temp`                                            | a valid sensor at or above `over_temp_shutdown − 5` (default panic 72 °C)                                                                                     | `first_seen`                                                                               |
| `thermal.relay_thermal`                                        | `relay_thermal_warning_level ≥ 1` — 1 (watch) or 2 (warn); 0 is none/not available, so presence alone is not proof                                            | the level                                                                                  |
| `thermal.throttling`                                           | none exposed → always historical                                                                                                                              | `first_seen`                                                                               |
| `wear.relay_cold_open` / `wear.stuck_relay_recovery`           | lifetime records → always historical                                                                                                                          | their counters (`relay_cold_open_count` / `relay_stuck_recovery_count`)                    |
| `wear.relay_life`                                              | lifetime record → always historical                                                                                                                           | the severity step, not the percentage (ordinary wear ticking 20 → 19 must not void an ack) |
| `wear.relay_transit_drift`                                     | lifetime record → always historical                                                                                                                           | `first_seen` (the firmware's own token for this rule is the constant `0`)                  |

The counters come from the status loop's latest `/status` reply and the config
view from the config loop's last `status/config` write, handed over through one
small locked holder. `status/current` is untouched — counters are a health
concern, not a display field.

**Gates.** The gateway evaluates its rules from caches that can still be unknown
and stays silent while they are: no `$GE` answer means no `safety.*` rules at
all, no `$GL` answer means no `wear.*` / `thermal.relay_thermal` rules (and
`/config` omits the relay block). The document therefore carries
`gates: {settings_known, relay_health_known, relay_health_supported}`; a closed
gate means **health incomplete**, never "no faults".

`relay_health_supported` is the _capability_ fact beside the two transient
gates: some controllers can never answer `$GL` at all, so their relay gate is a
permanent fact rather than a gap that may close. It is `false` only when the
written `/config` view's `d9_support` flag — the gateway's own RAPI ≥ 6.0.0 gate
for `$GL`, which makes `getRelayHealth()` return "feature not supported" without
sending the command — is an explicit boolean `false` _and_ `firmware` is
non-empty (the controller has answered `$GV`, the same reply from which the
gateway takes its protocol; before that the flag is the boot default and means
nothing). Everything else — no firmware yet, a gateway older than v6.0.0 that
publishes no flag, a non-boolean — means _may report_, keeping the transient
meaning. Data beats the flag: a relay block that does arrive closes
`relay_health_known` whatever it says. Two cases stay amber on purpose: a
D9-line controller on numbered firmware 9.0.0–9.1.x (protocol 6.0.0, so
`d9_support: true`, but `$GL` landed after that release and is in no numbered
release yet), and a gateway older than v6.0.0 (no flag). The web renders `false`
neutrally (muted), never as the amber incomplete a still-waiting gate gets
(#181).

**Document.** Merge writes only, and only when the projected content changes:

```json
{
  "reachable": true,
  "checked_at": 1794870706,
  "source": "http",
  "gates": { "settings_known": true, "relay_health_known": false, "relay_health_supported": false },
  "counters": { "nogndcount": 7, "gfcicount": 0, "stuckcount": 0 },
  "advisories": [
    {
      "id": "fault.no_ground",
      "category": "fault",
      "severity": "critical",
      "firmware_sticky": false,
      "acked": true,
      "first_seen": 1794177153,
      "last_seen": 1794870706,
      "classification": "acknowledged",
      "corroborated": false,
      "counter_token": 7,
      "first_observed": 1794870000
    }
  ],
  "alerted": {},
  "updated_at": "<server timestamp>"
}
```

- `checked_at` is the epoch second of the observation that produced the last
  write, `updated_at` the server timestamp of that write. `checked_at` is not a
  heartbeat: the document is written only on change, so the app treats a
  missing/stale document as "health unknown" and takes bridge liveness from
  `status/current`'s freshness banner instead.
- `first_observed` is a bridge-local watermark: the first time this bridge saw
  this `(id, counter_token)`. It is seeded from the stored document at start-up,
  so a restart neither re-stamps an observation nor re-alerts on one.
- **The change test ignores `last_seen`.** The gateway re-stamps it on every
  ~5 s evaluation pass for every live advisory, so it moves on every poll while
  nothing has changed; comparing it would make each 300 s poll a write. Every
  other field still counts as a change — `first_seen`, `acked`, severity,
  classification, `counter_token`, `first_observed`, the gates, the counters and
  the reachability/source transition — and each write stores that poll's fresh
  `last_seen`.
- `alerted` is the health alert's dedupe watermark (D3): `{<id>|<counter_token>:
<epoch seconds>}` for every critical, unacknowledged advisory this bridge has
  already pushed, written by the loop in the same pass that decides the push and
  pruned to the current ring. See [Push notifications](#push-notifications-fcm).
- The advisory list mirrors the gateway's live ring exactly — an entry that
  leaves the ring disappears (no synthetic history), and an acknowledged entry
  stays listed while the gateway still holds it.

**Failure paths.** A non-2xx or unreachable poll projects
`{reachable: false, checked_at, source}` and writes it **only on the
transition**; a 404 (endpoint absent, an older gateway) or a 200 that is not the
notification contract records `source: "unsupported"`. Unusable local credentials
skip the request and record `source: "unusable-credentials"`. The merge leaves the last
known gates/counters/advisories in place under `reachable: false` — a failed
poll never looks like an empty advisory ring.

**Cost.** One charger GET per poll: 288/day at 300 s, beside the status and
config polls. Firestore writes are the real changes only (zero in steady state)
plus one read of the stored document at process start.

### Claims reason (issue #159)

The gateway resolves every claim — manual pause, schedule, boost, limit, error,
solar divert, OCPP — itself, and firmware ≥ 4.1.5 answers the resolved
arbitration at `GET /claims/target`: which client currently wins `state`,
`charge_current` and `max_current`, plus the resolved target properties. That
answer is the **only** authoritative source for "why isn't it charging?"; the
bridge maps the winning client ids (`pi/claims.py`, treated as opaque names —
priorities are compile-time and version-dependent) onto a bounded vocabulary:

| `reason`          | Winning claim                                                        |
| ----------------- | -------------------------------------------------------------------- |
| `manual_override` | manual (65537) holds `state`                                         |
| `schedule`        | timer/schedule (65540) holds `state`                                 |
| `boost`           | boost (65539) holds `state`                                          |
| `current_limit`   | limit (65542) holds `state`, or holds `charge_current`/`max_current` |
| `safety`          | error (65543), shaper (65548) or temp_throttle (65549) holds `state` |
| `not_connected`   | no winner at all and the vehicle is known disconnected               |
| `unknown`         | no authoritative answer (see below), or an unmapped winner id        |
| `null`            | no restriction — charging/ready; the web hides the line              |

**Fail-closed.** When `/claims/target` is unavailable — firmware below 4.1.5
answers 404, the fetch can fail, the bridge may have just started — the derived
reason is `unknown`, and retained MQTT evidence **never** yields a confident
reason on its own: the retained `claim`/`limit`/`boost` documents carry no
authoritative freshness, so they are ingested as supporting evidence
(`ClaimsObservations`, the same locked-holder pattern as the health facts) that
enriches `detail` (boost type/value/remaining, limit type/value) and
corroborates, but structurally cannot move `reason`. The `schedule` reason's
active rule id is not retained evidence: it comes from the schedule loop's
`/schedule/plan` window, so the retained event list is not ingested at all. The
charger being offline is also `unknown`: the loop reads the tracker's online
fact beside its own fetch, so a stale arbitration never reads as current.

**Cadence.** The claims loop (`bridge.claims_loop`) has no polling interval of
its own — a `claims_version` change in an applied `/status` reply, a
`state`/`state_label` or effective vehicle connectedness change over either
transport, or a real outage or
recovery edge wakes it. Unchanged `/status` replies do not. A trigger landing
inside the debounce window is deferred to its close. A 300 s
safety cadence refreshes the document even if no trigger ever fires. One `GET
/claims/target` per fetched tick, debounced ≥ 5 s.

**Document.** `status/claims`, merge writes only when the comparable content
changes (the change test drops the write stamps and the moving boost countdown,
so an identical answer, an unchanged response or an identical retained
redelivery costs **zero** writes — the same economy as
`status/notifications`):

```json
{
  "reachable": true,
  "checked_at": 1794870706,
  "source": "http",
  "reason": "manual_override",
  "winner_state": "manual",
  "winner_current": null,
  "detail": { "claim": { "state": "disabled", "charge_current": 32000 } },
  "updated_at": "<server timestamp>"
}
```

`winner_state`/`winner_current` name the gateway's winning clients in the
firmware's own words (`manual`, `timer`, `limit`, …); `detail` carries the
evidence for the reason — the retained documents for the claim/limit/boost
reasons, the schedule loop's active rule id for `schedule` (the key is absent
when none resolves); `checked_at` is the
observation that produced the last write, not a heartbeat. `reachable` is
endpoint reachability — whether this loop's own `GET /claims/target` answered —
not the tracker's charger-online verdict: a charger the tracker flags offline
whose endpoint still answers writes `reachable: true` beside
`reason: "unknown"` (the offline fact folds into the reason), and only a
failed fetch writes `reachable: false`. Failure transitions
write `reachable: false` and `reason: "unknown"` once
per transition and merge over the last known winners — a 404 (old firmware) or a
200 that is not the claims contract is `source: "unsupported"`, and unusable local
credentials skip the request and record `source: "unusable-credentials"` instead
of `"http"`. `status/claims`
is counted under its own `claims` write kind.

### Access allowlist (`pi/acl.py`)

`pi/acl.py` syncs `private/acl.txt` (one Google account email per line;
`#` comments and blanks ignored) into Firestore `users/{uid}` grant docs
`{allowed: true, email}` — the docs `firestore.rules` checks for access. Each
person must have signed in once first, because the uid comes from
`auth.get_user_by_email`.

```bash
# Run with the venv that has firebase-admin installed. On the Pi that is the
# installer's venv; the repo-local pi/.venv works too.
/opt/chelevse/pi/.venv/bin/python /opt/chelevse/pi/acl.py
/opt/chelevse/pi/.venv/bin/python /opt/chelevse/pi/acl.py --prune
```

One result line per email (`ok <email> -> <uid>` or
`failed <email>: must sign in once first (then rerun)`), then a
`N granted, M failed[, K pruned, U unmanaged grants kept, T tokens removed]`
summary. It uses the same `private/bridge.env` / service-account key as the
bridge, prints `private.example/README.md` guidance and exits non-zero when the
key or `acl.txt` is missing, and also exits non-zero when any listed email could
not be granted.

`--prune` only deletes grants that have a string `email` and are no longer
listed. A grant with no `email` (for example one created by hand in the Firebase
console) is reported as `kept unmanaged grant <uid>` and left in place. When any
allowlisted email failed to grant, prune is skipped entirely — a typo in
`acl.txt` must not revoke the real user's access — unless `--force-prune` is
passed. For every pruned uid, that user's `fcmTokens` documents are deleted too,
so revocation also stops push notifications, and the summary reports the count.

### Energy history

Each successful status tick compares `total_energy` (kWh) with the previous
reading and increments `history/<YYYY-MM-DD>` by the difference. One write
moves both counters: the day's total and the bucket for the local hour the
bridge observed the delta in.

```js
history/2026-10-18 {
  kwh: 12.34,                        // the whole local day
  hours: { "19": 5.1, "20": 7.24 },  // Pi-local hour buckets (keys 00–23)
  updated_at: <server timestamp>
}
```

`hours` carries only the hours that recorded energy; a day written before
hourly capture existed has `kwh` and no `hours`.

The document id is the **local** date and the bucket key the **local** hour
(`datetime.now().astimezone()`), both taken from one clock read, so the day
rolls over at the Pi's local midnight and a tick cannot attribute its delta to
one hour and its document to another. Both counters use
`firestore.Increment`, so ticks and concurrent writes accumulate instead of
overwriting.

The write is a **field-path merge**,
``doc.set({…}, merge=["kwh", f"hours.`{hour}`", "updated_at"])``: the hour
segment is backtick-quoted (``hours.`<HH>` ``) because the SDK's field-path
parser rejects a bare numeric segment (`hours.21` is a syntax error, not a nested
path), and `pi/tests/fakes.py` enforces the same rule so a regression fails in
tests. Two simpler forms do not work. `merge=True` merges every leaf field path,
so nested maps deep-merge; it does **not** expand dots in keys (only `update()`
does), so a dotted `"hours.21"` key is stored as one literal field name rather
than a bucket. `update()` cannot create the document: it defaults to
`exists=True` and raises `NotFound` on the first write of a new day. The merge
list emits one write whose mask and transforms touch exactly `kwh`, that one
hour bucket and `updated_at`, so sibling hours and every other field in the
document survive. `Increment` on a missing field creates it, so no
read-before-write or transaction is needed. Elsewhere in these notes a stored
map key is written `hours["<HH>"]`, while the backticked dotted form
``hours.`<HH>` `` is reserved for the Firestore field path in a merge mask.

**Daylight saving.** Buckets are local wall-clock hours. On a fall-back day the
repeated hour merges into one bucket (both `01` hours accumulate under
`hours["01"]`, so that bucket can hold two hours of energy); on a spring-forward
day `hours["02"]` is absent. `kwh` stays the day's true total either way, so for a
day recorded since hourly capture began `sum(hours) == kwh`.

**Accuracy.** A delta lands in the hour the bridge observed it in, so under
normal operation the uncertainty is one observation gap: 10 s for HTTP
polling, or the time between MQTT snapshots (with 120 s HTTP reconciliation by default).
Failed or discarded observations can extend the gap.

`history/<date>` — not `history/daily/<date>` — because
Firestore document paths must have an even number of segments, and
`firestore.rules` exposes exactly `/history/{day}`. The first observation after
boot is a baseline and is never written (otherwise the all-time `total_energy`
would count as today's usage); at startup that baseline is seeded from the
existing `status/current` document. If the seed read fails (e.g. the Pi booted
before the network), the bridge retries it on later status ticks (at most every
30 s) and pauses history until it succeeds, so the eventual first delta still
starts at the last stored reading instead of dropping the downtime energy. A transient `total_energy == 0` reading when `total_energy > 0` is ignored and logged without wiping the baseline or advancing the observation clock, so a reconnect spike cannot follow a false zero reset; a genuine non-zero drop (`0 < total < previous`, firmware reset) logs `total_energy reset; rebaselining history` and starts a new baseline without writing a negative delta. Upward steps are checked against `_interval_step_allowance(gap)` over the elapsed monotonic gap (`CLOCK_BOOTTIME`): implausible jumps are dropped, logged, and rebaselined without adding to the accumulator. A failed history write does not advance the in-memory
baseline: the same delta is retried on the next tick, and lands in the bucket
for the hour that retry happens in.

### Day reconciliation (issue #161)

Operator-facing: what a reconciliation warning means and how to investigate
one is in [../docs/RECONCILIATION.md](../docs/RECONCILIATION.md).

A read-only audit of that history: every `RECONCILE_INTERVAL` (3600 s;
`0` disables the loop) the bridge compares today's `history/<date>` total —
the document's `kwh` plus whatever the accumulator still holds pending for
the day, read together under the apply lock so a flush cannot land between
them — with the charger's own `total_day` meter from the latest applied
`/status` observation; once per local day the same loop compares the
month's documents against `total_month` (the next section). The firmware
(≥ 4.2.2; this charger runs 8.2.3)
reports both in kWh, full precision, reset at the charger-local day/month
boundary (the same `time_zone`) and kept
across reboots. A gateway older than 4.2.2 reports no period counters at
all: the reconciler logs one informational line and stays inactive.

The counters ride the temp1–temp3 pattern: `parse_status` keeps
`total_day`/`total_month` for this path only, and the apply boundary drops
them, so they never reach `status/current`. Samples are validated between
evaluations exactly like `total_energy` deltas: an upward step the charger
could not have delivered in the elapsed time is rejected and rebaselined
(and a rejected sample is never compared — a corrupt counter can neither
clear nor damn a day), while a drop from a trusted level is the counter's
own midnight rollover or a mid-day firmware reset, rebaselined and stamped
in memory; a drop measured from a rejected (corrupt) baseline rebaselines
without stamping — it proves nothing about when midnight fell.

A divergence beyond `max(0.2 kWh, 1% of the larger side)` is **one bounded
single-line journal entry per (day, episode)** naming both totals, the gap,
the likely outage window `[last clean evaluation → first divergent
observation]` (local), and that no history or session data was modified;
it re-arms only when the gap changes direction or grows by ≥ 1 kWh.
The day and month freshness window is one configured feed interval (120 s
for healthy MQTT by default, 10 s for HTTP-only), capped at 240 s by
`reconcile.covered_window_sec`. If a failed or discarded poll leaves the
sample outside that window, the comparison skips. A regular tick gets one
recovery pass for a stale or previous-period sample or a skew hold. The
freshness gate still applies; if both comparisons are owed, recovery waits
for a new eligible pair from a single reply. No extra `/status` request or
archive pass runs. A
bridge-high gap outside tolerance can be held if it fits the energy the
charger could deliver since sampling at its ceiling (48 A at 253 V). On
the day side, if the bridge was already materially ahead at the sample's
checkpoint, the normal divergence path still applies. A held month slot
stays open until a newer eligible day/month pair from the same applied
reply can be compared without a skew hold or day rejection.

An in-window sample can still look clean because the bridge grew after it.
For each accepted `/status` reply, the sink captures one local observation
time under the apply lock before I/O. The meter delta, day and month samples,
and day checkpoint use that time even if a write crosses midnight.
The accumulator retains accepted energy by date for the life of the process.
For bridge-applied deltas, `Δ(archive + pending) = Δ(accepted day kWh)` for
each date, even if the local clock leaves that date and then returns.
Before recording a clean day it subtracts growth after that checkpoint from
archive plus pending, including growth already flushed. If the charger was
ahead beyond tolerance at that instant, the verdict is `held`: it neither
clears the episode nor consumes the once-per-day month slot, and waits for
a sample that includes the growth.

The day-close marker certifies settlement of the **recorded meter** only:
no pending meter delta and no overlapping open or pending session write.
It proves neither charger agreement nor complete session attribution.
History must not gate settlement on `held`.

Warnings need **warning authority** — evidence that both sides measure the
same period in the same time zone. The day comparison unlocks it only
after observing one `total_day` rollover within ±1 h of Pi-local midnight
(wall clock, either side; a clean pair of numbers alone proves less than
it appears to). Until then divergences are informational notes, never
warnings. Two observations say the opposite and are each journaled once,
distinctly, while they stand: a reset at the wrong hour (a time-zone or
period mismatch suspected) and a trusted sample pair that crosses local
midnight _without_ dropping — the counter is not measuring the Pi's day.
The latter also revokes a grant it contradicts. The probe is conservative:
if the counter's current value could have been delivered since midnight
(judged by the same step allowance that validates jumps), a
reset-and-rebuilt counter explains it just as well and nothing is
concluded — an overnight outage's recovery never reads as a mismatch.
Authority is in-memory only (the zero-write design persists nothing):
every restart — each deploy — drops it and the next observed midnight
rollover re-grants, so informational notes for up to ~24 h after a
deploy are expected, not a sign of degraded detection.

### Month reconciliation (issue #161)

Once per local day, the same loop compares the month: one documentId range
query over the month's `history/{date}` documents plus every month day's
still-pending energy (gathered under the same apply lock as the day read)
against `total_month` from a second guarded counter stream fed by the same
applied `/status` observations. The tolerance, the episode bounding, the
zero-writes guarantee and the freshness treatment are the day machinery
reused — the month sample is held to the same clamped window, and a
sample that predates the local month line (just past midnight on the 1st)
waits for a same-month sample instead of comparing October's counter
against November's archive. The month's warning authority is one clean
_day_ comparison: the day comparison proving the shared period semantics
and time-zone alignment is exactly what the month needs, since the month
counter rides the same observations and resets on the same local clock —
and the same non-reset evidence that revokes the day's grant revokes the
month's with it. The month counter's own non-reset — a `total_month` that
sails across the month line without dropping, a cumulative counter —
revokes the grant and withholds it: clean days prove the day's alignment,
not a cumulative counter's, so the month stays informational until that
counter is observed resetting at a month boundary.

A divergence near **1000×** at either period is not lost energy — it is a
Wh-scaled counter (a firmware variant or misconfiguration) — and is
rejected with its own bounded line naming both totals once the bridge
total reaches ~1 kWh; below that a ~1000× ratio is what an outage's
opening looks like (a whisker of observed energy against a charger that
delivered on its own schedule) and is warned like any divergence. Either
way it is never reconciled.

**Zero writes, ever — for this seam.** Charger-counter reconciliation
reads and journals; it never corrects, backfills or repairs anything, and
no measurement field is ever touched. Its sibling seam below adds the one
narrow exception to "reconciliation writes nothing": additive disclosure
metadata on field paths the reconciler owns, never a measurement. The
chain's shared charter (#212): **detection never corrects; the verdict
only discloses.** A divergence is evidence for a human decision, not an
automatic one.

### Sessions-archive reconciliation (issue #212)

The second link of the chain: on the same `RECONCILE_INTERVAL` loop, after
the charger-counter comparisons, the bridge compares each trailing day's
`history/{date}` total with the **sessions archive** on the same
observation basis the tracker's interval list holds — the allowed per-tick
`session_energy` deltas, attributed to the local day each tick was
observed in and accumulated in memory exactly like the history
accumulator's half of the same ticks (its `pending_for_day` accessor
pattern: reads under the sink's apply lock). A
session straddling midnight therefore cancels precisely — both sides carry
each tick's delta on the day it was observed — which is what makes the
comparison's zero meaningful.

A day's verdict is **deferred until final**: it is computed only once no
open charging session overlaps the day (checked against the tracker's open
interval; the ~3-day trailing window bounds the wait against the 48 h merge
cap), because that is the moment the day's intervals exist in the archive
in their final form. A day still overlapped when the window ages it out (a
pathological multi-day continuous block) takes the explicit `gap_wh: null`
mark too — its basis never settled, so its absence must not read as clean.
The verdict is raw and exact: `gap_wh` = the day
document's `kwh`×1000 plus still-pending energy, minus the session-basis
Wh — **no tolerance band** (the band rule stays the charger-counter seam's).
That number is an interval-attribution statement, not a statement about
what the `$` in History covers: the two coincide only when every
overlapping session's intervals account for its `wh` (the web's
`sessionIntervalsValid` band); a session that falls back to its aggregate
`wh` moves the pricing pass and this interval basis apart. History uses
recorded day meters for energy and reconciles settled readings against the
spans it priced, as described in [History period cost](../ARCHITECTURE.md#cost-semantics).
It is written once, only when nonzero, as a `["gap_wh"]` field-path merge
that cannot create, touch or clear `kwh`, `hours` or any other field.
Exactly zero writes nothing. For bridge diagnostics, a `gap_wh` **number**
is the raw gap, **null** marks a day that
cannot be verdicted honestly (see the precision rule below), and
**absence** for a day at or after `recon_from` means evaluated clean. Both
writes are counted in the write counter's `history` kind — one write per
divergent day, once ever, plus the marker — so the steady state is ~zero
writes per tick.

A marker document (`history/_reconciliation`) carries `recon_from`, the
date verdicts start: days before it are legacy/unknown, and a day at or
after it with no `gap_wh` is clean. `gap_wh` and this marker are legacy
bridge-side metadata with no web consumer. On a fresh install the marker is set to
2026-10-19 (preceding 2026-10-20) and one bounded first-run backfill
verdicts the trailing ~60 days from it — one day-document range query plus
one sessions range read — so the known intervals-short days (Oct 22/31,
Nov 1/13) get their verdicts in a single pass. On every restart the same
recompute rebuilds the trailing window from the day documents and the
stored intervals, and re-verdicts the finalized days it can attribute
exactly; already-clean days produce zero writes. One precision rule keeps
the restart honest: a stored interval that straddles a local midnight can
only be re-attributed by the constant-power split (the same span machinery
the web prices by), so every day such an interval touches gets no verdict
from that process rather than judged on an approximation — a verdict
written once is exact or absent. Those days carry an explicit
`gap_wh: null` unknown mark instead of silence: absence is the clean
verdict's own mark, and silence would hide the uncertainty.
A failed mark write retries on the next tick — even while a retrying
first-run prime is still failing — and the mark is write-once like
every verdict. A day whose final window visit itself failed (a read, or
the verdict write) is retried for one further local day,
presence-guarded by its own re-read and on a basis the in-memory
accumulator still guarantees, before its silence is accepted; the retry
horizon matches exactly how long that basis holds the day. On restart,
the prime reads and reseeds that same one extra day and reconsiders it when
it is still unmarked, so a restart between the failed final visit and its
retry cannot strand the day. The existing straddle rule still applies to
that extra day: approximate attribution produces `gap_wh: null`, never a
numeric verdict. A verdict is therefore never derived from a half-trimmed
or approximate basis. A clean stop preserves the measured prefix for reseeding;
the live basis then counts only growth after its stored counter close. An
unclean stop can still drop the unsaved tail (300 s cadence plus sample age
and checkpoint scheduling/commit delay with healthy observations and
successful scheduled checkpoints). An invalidated provisional merge can
defer periodic writes until close or clean shutdown. An exact day's verdict
can disclose that loss.

**Fault localization — which layer lost the energy.** The two seams
bracket the archive between the charger's meters and the sessions store:

| Charger-counter seam (above) | Sessions seam (`gap_wh`) | The loss is in…                                                                                                                                  | Start with                                                                                                                                                       |
| ---------------------------- | ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| diverges                     | clean                    | the observation/day-doc layer: the history feed or the charger-counter comparison lost energy while the sessions archive agrees with the day doc | the [#161 runbook](../docs/RECONCILIATION.md) — outage window, counter lines, hand compare                                                                       |
| clean                        | diverges                 | the sessions archive: the day doc holds energy the session's intervals lost (the restart/intervals-short class; `wh` may still be whole)         | the day's `sessions/{id}` documents: read `intervals` against `wh`. Use `gap_wh` only as a bridge interval-basis diagnostic, not as an input to History pricing. |
| diverges                     | diverges                 | layered — the observation loss is upstream of the sessions store                                                                                 | seam A first: resolve the day-doc divergence, then re-read the verdicts                                                                                          |

### Charging sessions

The charger keeps `session_energy` (Wh) and `elapsed` cumulative for the whole
plug-in event, and the tested firmware (v5.1.5) usually clears them when the
vehicle disconnects — but not reliably (#229). A replug can open on the previous
session's figure, and a charger restart mid-plug-in restarts its own `elapsed`
timer while the counter keeps its value, so neither counter is a trustworthy
plug-in boundary on its own. The bridge keys on the one edge it observes itself,
the vehicle-absent tick — taken only after two consecutive ticks report the
vehicle absent, so one bad `vehicle: 0` reading while the car is plugged in
cannot split a plug-in (#240) — and treats a pause, a scheduled-window end or a
manual stop as the charging _state_ ending, not the session. A session is
therefore normally one plug-in event, written as one document — a counter reset
the bridge itself saw while the car stayed plugged in keeps that one document,
its `wh` spanning the epochs — with one recorded exception: a cleared counter
epoch is its own document when its charging block does not touch the previous
document, whether or not an observation covered the boundary. An unobserved
clear is split by default (the cleared-epoch policy, below), because whether the
car stayed plugged in across that boundary cannot be told from the stored
evidence — and a clear the run itself watched (two consecutive live readings
below the stored close) decides the same boundary even when the new epoch had
already regrown past that close before the first charging reading: the
direction test alone cannot see that boundary, the witness can. A contiguous
cleared block fuses into the previous document instead:

```
sessions/1792345678   { started_at, ended_at, wh, elapsed, counter_close_wh?, intervals? }
```

**Open-block checkpoint (#263).** While a charging block is open and growing,
the bridge projects it into its session document every 300 s
(`SESSION_CHECKPOINT_SEC = HISTORY_FLUSH_SEC`; not configurable). The cadence
starts when the block is applied; either a status apply or a scheduler tick can
service it. A periodic attempt shares a 5 s RPC budget across lookup, CAS
readback, and writes, with SDK retries disabled. This limits how long a
stalled periodic RPC holds the apply lock when systemd starts its 90 s stop
window. Shutdown uses a separate deadline: 82 s from stop for history and
session RPCs (up to 5 s each), with the final 8 s reserved for day-close
markers and overhead. Idle and unchanged plateaus add no periodic writes. A
judged rebase can require a checkpoint correction at unchanged Wh: it saves
the new raw close and its acquisition time without advancing the measured
interval or status receipts when the sample has no usable timer. Clean
shutdown still forces a checkpoint without waiting for the deadline. Otherwise
the projected `ended_at` is the last trustworthy positive charging observation.
The projection adds `open: true`, an ephemeral process `writer` token and a
monotonically increasing `seq` within that writer. An in-progress document is
readable exactly like a closed session: History can price its archived prefix
and only the residual live tail; repair tools refuse it. The History copy
“They appear after a car unplugs” is unchanged: a checkpoint can make a row
visible before unplugging. Finalizing removes the three metadata fields.

On boot the bridge looks up the explicit `open` marker. It measures subsequent
growth from that document's `counter_close_wh`, not the status seed, and keeps
its archived `wh` separately for the accumulated path. The stored tail is
the same charging block and is extended once, even if the charger timer moves
its aggregate start or the first reading is judged a restored counter. The
single interval is priced over its full extended span, as for any resume.
A connected pause without a corroborating positive close
keeps the checkpoint resumable; only a freshly observed numeric `vehicle: 0`
confirms that the car left during downtime. A missing or cached vehicle reading
does not prove it. A zero or missing reading at shutdown does not replace the
last positive counter, timer, or measured basis. A fresh zero after resume
resets the live counter baseline inside the persisted interval. A failed
lookup postpones session writes and is retried. Day settlement and archive
reconciliation wait for the lookup, live classification, and any pending
marker retirement.

The writer latches the archive/counter pair before the first write. Conditional
updates and create-if-absent protect both checkpoints and close retries: a lost
acknowledgement adopts the committed version without adding the block again,
and a foreign change is left intact. A failed periodic write does not mark
growth saved; the next cadence retries it even if the counter has plateaued.
If new evidence changes which row the block should belong to, the bridge
leaves the last checkpoint intact until close or clean shutdown. It then
moves the projection in one conditional batch: restore the borrowed row and
write a separate block, or merge into the original row and delete the
temporary row. Clean shutdown leaves only the current block open. A rejected
batch preserves the last checkpoint; an ambiguous acknowledgment is confirmed
only by exact readback of both results. Deferring the periodic move can
extend the unsaved window before an unclean stop.
After a final close or marker retirement,
a stale seed can be suppressed only if a closed row covers its exact Firestore
status revision. A candidate read failure on an ordinary close retains
the completed block and interval for retry. A retirement conflict logs the
exact id and prevents another open marker until ownership is proved on refresh
or that id is no longer open. Look for `session checkpoint: <id> (<Wh> Wh)`
on each confirmed projection, `session checkpoint failed` for write errors,
`session lookup failed` for candidate read errors, and `session resumed:` /
`resumed accumulation stands on` on restart. Deploy while idle if possible:
the stop still runs the old process, and this periodic bound only takes effect
once the new process is running.

`wh` is the charger's `session_energy` — unless that cumulative covers more
than this plug-in, when `wh` becomes the tracked per-tick deltas summed across
it, the same observation basis as `intervals`. That happens when the bridge saw
the counter reset while the plug-in persisted — inside a charging block (#195)
or between blocks (#212) — so the cumulative is only the last epoch's, and when
the plug-in opened after an observed disconnect on a counter the charger did not
clear (#229 — _carried_: the last fresh raw reading was positive, since a
cleared counter reports `0`, and this plug-in's first fresh reading is at or above
it), so the cumulative still holds the previous session's energy. A judged
restore rise or a rollback opening a new plug-in also uses this accumulated
basis (#267): the older counter level is not energy this plug-in drew. A
carried plug-in that never grew writes no record at all, rather than a phantom
holding the previous session's figure. `elapsed` is seconds — the charger's own
timer, which a mid-plug-in restart resets, so read it as the charger's view
rather than a plug-in-cumulative duration.
`ended_at` is the stop time and `started_at` comes from the charger's own timer
(`ended_at - elapsed`), never from when the bridge booted.

`intervals` records **when** that energy was actually drawn: one entry per
contiguous charging block, `{started_at, ended_at, wh}`, in start order. The
bridge opens an interval when it first sees `state: 3`, adds each charging
tick's `session_energy` growth to it, and closes it when the state leaves 3 (or
at finalisation). The bounds are observation times — the charger's transition
happened between two polls, so an interval starts at the first tick that saw it
rather than at the aggregate's charger-timer start (and a wall-clock step that
inverts the pair makes the close the observed open plus the measured span, see
below). The web app prices each interval over its own start and end, which is
what makes a paused session accurate.

**What the intervals are guaranteed to account for.** In a session the bridge
observed end to end with no counter reset, the intervals add up to `wh` except
for the session's first charging tick, which only supplies the baseline (so up
to one poll of energy can be missing — ~0.03 kWh at the charger's ceiling). The
equality is _not_ universal:

- an **unclean restart mid-charge** can leave the unsaved tail out of the
  intervals and sometimes out of the total, as detailed under accepted limits;
- a **cleared epoch first observed on a non-zero baseline** (a block whose first
  live reading is 2000 Wh after the counter was cleared) keeps the energy drawn
  before that observation in `wh` only: the new epoch's document holds its exact
  raw close while its interval list measures from the first observation, so their
  sum sits below `wh` by that pre-observation energy (H.24);
- a **carried counter** (#229) — a replug the bridge saw, on a counter the
  charger did not clear — makes `wh` this plug-in's own growth, measured from
  the first tick the bridge observed (after a boot with the vehicle unplugged,
  up to one poll of energy can be short — it replaces a multi-kWh over-count):
  the previous session's share is already in that session's own document, and
  nothing is written for it here. A carried plug-in that was never seen to grow
  writes no record (no phantom), and a record written from one never merges into
  the previous session's (below). Records written before #229 hold the whole
  carried cumulative; the seven known ones are corrected by the repair tool's
  `--carried` mode (Maintenance);
- a **counter reset while the plug-in persisted** is accumulated into `wh`
  (#195 in-block, #212 between blocks): once the bridge sees the counter
  reset — inside a block, or between blocks with no disconnect observed since
  the plug-in began — `wh` becomes the sum of every epoch's observed per-tick
  deltas — the same basis as the interval list — because the charger's own
  cumulative then covers only the last epoch. A between-blocks reset also
  restarts the charger's timer, so the record adopts the plug-in's observed
  first charging tick as its earliest start and merges with the pre-reset
  block's record instead of double-counting beside it. Records written by
  older bridges still diverge, disclosed rather than repaired: pre-#195
  documents carry the last epoch's cumulative (their list can exceed `wh`),
  and bridges between #195 and #212 shed a between-blocks reset's pre-reset
  epochs from `wh` — the resume-band shape whose list exceeds `wh` and is
  priced as a bounded undercount by the aggregate;
- a **judged restored-counter rise** adds nothing to `wh` or the interval.
  Subsequent growth is measured from the new baseline, and the raw jump
  cannot come back through the merge. A **rollback** that opens a new plug-in
  similarly keeps only its measured growth; one inside the same plug-in
  preserves its accumulated epochs;
- a **dropped implausible step** with no known charger capability stays in the
  charger's cumulative: `wh` keeps it in a plain plug-in while the list goes
  short, and in a reset-seen plug-in `wh` drops it too — keeping the interval basis;
- a **wall-clock step** with no measured span (below) leaves that interval's
  energy in `wh` and in no interval.

**No interval is fabricated.** Its bounds are wall-clock times the bridge
observed, and when a step inverts them the duration comes from a measurement:
the bridge stamps `CLOCK_BOOTTIME` when it opens an interval, beside the
wall-clock `started_at`. When the wall clock steps backwards between open and
close (an NTP correction, a manual set), the pair's endpoints would invert, so
the duration is taken from that measurement and only the absolute wall-clock
anchor is inferred (`ended_at = started_at + measured`) — the interval is kept
and the derivation is logged. The anchor is the pre-step open, so a derived end
can land after the session's own aggregate `ended_at`, which is recorded on the
corrected clock. A step that does not invert the pair takes no derivation: both
bounds stay the observed wall-clock times, so that interval's stored span is off
by the step (a backwards step shortens it) with no line logged. When the
interval clock measured nothing across an inverted interval (a frozen or
too-coarse reading), there is no duration to anchor the pair to: nothing is
written, and the energy stays in `wh` like any other unmeasured part of the
session. The stored shape stays `{started_at, ended_at, wh}` either way.

The session writer judges counter steps against the highest positive
`pilot` (A) × `voltage` (V) it has seen this process, including the status
seed. This is advertised capability, not instantaneous `power` or `amp`;
a later lower pilot does not shrink it. The allowance in Wh is
`min(25,000 W, 1.25 × capability in W) × gap in hours + 50 Wh`.
Without a capability reading, the legacy 25 kW bound still applies.
A rise above the allowance is a restored counter, not energy. A drop is a
rollback only if its landing level exceeds what the charger could have
regrown from zero in the gap.

The bridge measures from the previous fresh usable charging reading in
the same plug-in. On a new plug-in it discards the prior charging gap and
measures from the last fresh raw reading (even if a cached or missing
counter already opened the interval). If an unplugged reading confirms the
previous charging close on a carried counter, the new plug-in receives
positive opening growth that fits this raw gap. Rollbacks compare with
the last fresh raw reading in any state. A rollback can still be a rise
relative to the previous charging reading; that step must fit the rise
allowance, and the tick still logs only the rollback. Cached MQTT replays
do not advance either timestamp. The clock is
`CLOCK_BOOTTIME`, including suspend (`time.monotonic()` on platforms that
lack it). A checkpoint resume judges its first step using the wall-clock gap
from the stored `ended_at`; a negative wall gap is unknown. A status seed
alone has no counter observation time.

**Close-tick credit.** When charging stops with an interval open, a fresh,
positive `session_energy` rise is added to the interval and plug-in total if
it fits both the generic allowance and the known charger capability. The
same observation's `total_energy` step must be accepted by history,
non-negative and within 50 Wh of the session step. The credited reading becomes the raw close and the next
block's starting baseline, so the step is not counted twice. The timer and
its start calculation are unchanged. Success is silent.

A non-positive step is never negative energy: it is dropped and the tick's
reading becomes the next baseline. What it means depends on where it happens,
and each case has its own journal line:

- `interval opened: baseline <n> Wh` — a fresh interval starts here (a new
  plug-in, or the resume half of a pause). A first reading can establish the
  baseline without adding energy; a new plug-in's cleared counter is routine,
  not an anomaly.
- `interval step skipped: counter reset inside the open interval (<Δ> Wh, <gap>)`
  — the counter went backwards while an interval was already open (a firmware
  restart mid-session). The step is dropped and the reading becomes the new
  baseline. The plug-in's accumulated total keeps the epochs before the reset
  (#195), so the finalized `wh` sums every epoch while the charger's own
  cumulative restarts.
- `interval step skipped: counter reset between charging blocks while still
plugged in (<Δ> Wh, <gap>)` — the same reset observed at a block boundary
  with no disconnect seen since the plug-in began (#212): the step is dropped,
  the reading becomes the new baseline, and the accumulated total keeps the
  pre-reset epochs, so the finalized `wh` equals the interval-list sum. A
  boundary drop _after_ an observed disconnect stays silent: it is a new
  plug-in's cleared counter, and the accumulation simply restarts there — it
  must never span two plug-ins (#195).
- `interval counter rebaselined: +<Δ> Wh in <gap> exceeds the <n> Wh deliverable …`
  — a restored rise becomes the baseline; neither the interval nor `wh` gets the jump.
- `interval counter rolled back: <Δ> Wh in <gap> to <reading> Wh …`
  — the landing level could not have regrown from zero. This replaces the
  reset line on that tick and rules out both cleared-epoch tests for the block.
- `interval step dropped: <Δ> Wh in <gap> exceeds the <n> Wh the charger could
deliver` — the legacy generic bound dropped the step. The energy stays in the
  charger's cumulative and the interval stays short; in a reset-seen or
  carried plug-in `wh` drops it too, keeping the interval basis.
- `interval span derived: wall clock moved back <step>s; <duration>s measured on
CLOCK_BOOTTIME (<wh> Wh)` — the wall clock was corrected backwards while the
  interval was open. The interval is kept with the measured boottime span as its
  duration; only its wall-clock anchor is re-derived. This is a clock incident,
  not bad data: no entry is dropped.
- `interval dropped: wall clock stepped backwards and no measured span (<wh> Wh)`
  — the same step, but the interval clock measured nothing to re-anchor the pair
  with. Nothing is written for that interval; its energy stays in the aggregate.

Two further lines name the plug-in edges the session machinery keys on (#229),
neither of them a step:

- `vehicle gone: the plug-in ended; the next charging block opens a new
plug-in's accounting` — the plug-in's own boundary, logged once per plug-in on
  the second consecutive tick that reports the vehicle gone (one absent reading
  is tolerated as a bad `vehicle: 0`, #240; the vehicle stays gone for many
  ticks, so the line is not repeated). A disconnect observed in only one
  snapshot never reaches that tick, so its absence from the journal is expected
  (the accepted limits below). Until #229 the journal could not tell a
  replug from a charger that restarted its timer while the vehicle stayed
  plugged in; this line is the discriminator, and it is what makes the carried
  test below trustworthy;
- `session opened on a carried counter: <n> Wh at or above the previous
session's <m> Wh after an observed disconnect; this plug-in records only its own
growth` — a plug-in opened on a counter the charger did not clear (#229). The
  first fresh charging reading is compared with the last fresh **raw** reading
  whether charging opened directly or on a cached or missing counter.
  A non-zero first reading at or above a positive raw baseline can be carried;
  a lower, deliverable landing stays on the cumulative path. If no timed raw
  reading is available, the bridge keeps the legacy baseline comparison.
  The generic step bound can withdraw a carried reading when it drops the
  boundary step. A judged restore or rollback instead follows the rebase rules
  above.

A stored interval carries no boottime sample (the document shape has no room for
one), so a reversed pair read back from Firestore cannot be re-anchored: the
merge path still drops it and says so on the unusable-entry line below. The
derivation only happens when the bridge closes an interval itself.

A cap fold is logged too, naming the session, how many intervals it folded and
how many it kept: `session <label>: <n> oldest intervals folded into
<start>–<end> (<wh> Wh); <m> kept`. Nothing is lost to a fold — `<wh>` is the
sum of the folded intervals. Only unusable entries are dropped, and they have
their own line: `session <label>: <n> unusable interval(s) dropped`.

Because of those cases the web app does not trust the list blindly: it
prices per interval only when the intervals add up to the session's `wh` within
`max(250 Wh, 2%)` and otherwise falls back to pro-rating the aggregate. So a
session with intervals _and_ a divergent energy total still shows a correct
figure — just computed the older way.

The aggregates are unchanged and still describe the whole plug-in: `wh`,
`elapsed`, `started_at` and `ended_at` mean exactly what they meant before
intervals existed, so an older reader (and a session with no intervals, see
below) is unaffected. `intervals` is absent when no interval had positive
energy — a zero-wh plug-in is skipped entirely, and a legacy seed-only close
that represents unarchived energy writes the aggregates alone rather than
inventing a block. Such a record is priced by the old uniform pro-rating.

`intervals` is capped at 100 per record (`MAX_SESSION_INTERVALS`). Past that the
oldest entries are folded into the oldest retained interval — its start becomes
the earliest dropped start and its energy their sum — so the list keeps the most
recent 100 blocks in start order without losing energy (the fold is logged); only
that folded head is pro-rated over the idle stretch it spans.

A usable checkpoint on restart preserves the measured prefix and extends its
interval in place. Without one, the legacy fallback uses `status/current` to
seed `session_energy`: the new interval measures growth from that baseline
only. The uncheckpointed prefix can survive in the cumulative `wh` but not in
the interval list, or be missing from both; a list that is too short to price
by interval falls back to the aggregate. The bridge does not fabricate
intervals for energy it did not observe.

On a `state 3 → non-3` edge without a latched checkpoint candidate, the bridge
looks up the most recent session. It **merges** the new record into it (keeping
the earlier `started_at`, the later
`ended_at`, and `max(elapsed)`, with `wh` decided by the energy rules below)
when the previous interval still
touches the new one, the start is within 120 s, or the counters kept growing
while the plug-in continued (with the previous record less than 48 hours old).
That third test has two readings. Normally it needs the vehicle still plugged in
and both counters grown — including `elapsed`. But a charger that restarted
mid-plug-in reset only its own timer, so the top-up block closes on a smaller
`elapsed` and used to be split off as a second document (#229); when the tracker
watched the plug-in from its first charging tick to this close and the block's
`wh` already covers the plug-in (the per-tick accumulation, or a counter the
charger carried into the block at no more than the charger could deliver in one
observation window), that vouching replaces the timer and vehicle half of the
test. The window is fixed at 120 s (~883 Wh at this charger's cabinet limit),
independent of polling cadence: it is not a reading of the live poll, because the
tracker's gap is the charger's own MQTT publish stream — or the status interval
without MQTT. A reconcile cadence wider than the default therefore raises only
the MQTT stream's upper bound, and can leave a restarted-timer block split when
its creep outgrows the window; a narrower one leaves the bound unchanged. The
real cases' 0.05–2.1 Wh creep sits far inside at the default. A boot is never
vouched by the legacy opening test, and that is structural rather than a
wall-clock comparison: only a block of a plug-in the tracker watched continue
can earn it. A usable checkpoint supplies its own identity for resuming the
block; without one, a mid-charge boot keeps the legacy merge tests. Later
blocks, after a pause the tracker saw, can be vouched like any other. This makes
pause/resume and back-to-back scheduled windows one record instead of two
documents that double-count the same cumulative energy.

It never merges across a disconnect observed _before_ the plug-in opened
(#229). There the previous record is a different plug-in's, and the charger's
counter may still hold that session's energy: folding one into the other's
document would count that energy twice (or, on `max`, lose the earlier record's
own share). Pause/resume, back-to-back windows and a timer restart are all
continuations of one plug-in; a replug is not. The disconnect has to come
first: the flag is monotone and is set once the second consecutive absent tick
is observed, which can precede a later close in the same plug-in, so the merge
reads it as sampled at the plug-in's open and is independent of that timing —
which is why a restart with the car plugged in, closed by the unplug, leaves one
record and not two.

The merged write keeps the previous document id; a brand-new session uses the
Unix timestamp of `started_at`.

Every session write also records `counter_close_wh` when the charger gave a
usable raw figure: the charger's own `session_energy` at the document's last
**usable** reading, taken from the same fallback `wh` uses — the credited close
or the last positive charging reading, otherwise the close tick's own positive
figure. A zeroed close tick keeps the last charging reading.
A merged write normally keeps the new record's close, not the previous
document's. A boot-seed replay or a credited close can still be behind the
prefix the merge has already settled. In that case a known raw close does
not move backwards: doing so would count settled energy again. The bridge
keeps the latest raw reading for step validation but excludes the settled
portion from later growth in the same counter epoch. Trimmed close energy
also stays out of the plug-in accumulation if a later reset makes that
accumulation the record's `wh`. If the prefix lookup fails, later session
observations wait in memory and replay in order once it succeeds. The live
stop stamp and lifetime-meter ingestion do not wait for replay. The queue
coalesces redundant samples without moving meter steps or status receipts.
If more than 256 samples would remain buffered, the bridge logs incomplete
session measurement, discards the backlog, and waits for a confirmed unplug
after lookup recovery before measuring a new plug-in. It does not bridge
the discarded interval. Shutdown can also lose buffered observations if
replay cannot finish within the stop budget. If a legacy prefix has
no raw close, a close absorbed below that prefix leaves provenance unknown
rather than inventing a raw baseline. The field holds **the counter, not the
document's energy**: a carried
plug-in's `wh` is its own growth and a reset-seen document's `wh` is the
per-tick accumulation, while `counter_close_wh` stays the raw figure, so the
two differ exactly where the difference matters. The field is optional —
records written before it existed have none, which is **unknown, never
zero** — and a document the current code writes can lack it for the same
reason: a final close whose last charging observation is a zeroed counter and whose
close tick offers no usable positive figure is unknown, not zero (that reading
cannot be told from a transient zeroed snapshot, and a stored `0` would claim
a cleared counter), so the field is omitted while `wh` survives from the
accumulation. An open checkpoint instead stores its last trustworthy positive
counter as the continuation baseline. A fresh zero after resume is a separate
observation, not a replacement for the stored baseline or, on its own, proof
of a cleared epoch. A merged document
whose new record lacks it stores no close either — the earlier close is not
carried over — and takes the legacy path on a later merge.
**Precondition for the continuation rule (#245, PR-2):** a
stored close is this document's own last observation, so it is a valid delta
baseline only for a block that continues the same counter epoch; when the
field is absent the rule must take the legacy path rather than invent a
baseline from `wh` or the intervals. It is never backfilled, so it accumulates
from the first post-upgrade write. The boot marker lookup and resume path
use it with archived `wh`; merge direction tests and seed replay protection
also consult it.

The stored close also decides a **continuation** (#245). A block whose first
live charging reading is **at or above** the previous document's
`counter_close_wh` is the next observation of the same counter epoch — a
direction test, not a magnitude band — and the energy drawn since that close is
exactly `block_close − counter_close_wh`. The merge then writes the previous
figure **plus that raw difference** and moves the document's close to the
block's. `max()` is not used on that path: the two figures have different bases
— a raised or reset-accumulated `wh` exceeds its own close, a carried record's
`wh` is only its own growth — so comparing them would keep the raised figure
and lose the continuation, or, where `wh` sits below the close, keep the
smaller. That applies to a carried or vouched block as much as to a plain one:
the record's `wh` stops at its own close, so counting from that close counts
each Wh once, and `max` is right only where the block's close equals the stored
one (a pause that added nothing). A carried accumulation that drops a step
under the generic bound keeps the legacy accepted basis (`max`), because the
raw delta would re-admit the rejected jump.
A judged restore vetoes raw continuation and cleared-epoch arithmetic until
the new baseline is settled or the plug-in ends, even across a pause with no
growth or session write. If the existing identity rules select a merge, the
settled prefix gains only the new block's accepted growth. When its first
accepted seed-derived step before the restore overlaps the counter range
already covered by that prefix, the overlap is removed from the aggregate,
interval and live archive basis. An equal first poll can still leave the seed
as the baseline; revisiting its value after a clear cannot. Once a rollback
settles, a later clean block can continue from the
confirmed raw close. The continuation rule gains no magnitude test because
only the observations have a measured counter gap. An ordinary zero-growth
pause can still log
`counter continued … (0 Wh since that close)` — the line says the counter
continued, not that energy was added. The document id, `started_at` and
`elapsed` follow the merge rules above. The direction test alone cannot see a
boundary this run already watched: **two consecutive** live `session_energy`
readings **below** the stored close since that document was written — in a
charging block or across idle polls — prove the counter was cleared, because
within one epoch it only rises, so the block is a new epoch's however far it
regrew before its first charging reading. Two readings, not one, on the same
convention as the disconnect debounce (#240): the firmware can zero
`session_energy` on a single end-of-charge payload, and treating that lone tick
as a clear would veto a genuine pause/resume and let `max` put back the baseline
the previous block had just corrected. That witness vetoes the **continuation**
and decides the boundary: a block whose first positive live reading is itself
below the close is decided by the cleared-epoch rule below, where the witness is
simply more evidence for a boundary already visible; when the clear regrew past
the close before the first charging reading, only the witness can see it, and
the witness alone decides the cleared epoch, so the block takes the
cleared-epoch policy's document rather than the legacy `max` (the residual limit
below is the unwitnessed case).

That same evidence trims the legacy **stale seed** step. Without a usable
checkpoint, a boot measures its first step from the persisted `status/current`
baseline, and that baseline
can predate the previous document's close; the step then contains energy that
document already holds. On a continuation the merge subtracts
`min(first interval, counter_close_wh − seed_wh)` from the **new block's** first
interval — never from the earlier document's — so the merged list stays
truthful without a flag and without trusting the per-tick accumulation. A step
that is entirely pre-close energy is dropped rather than written as zero; the
part of an outage the bridge never observed still stays in `wh` and in no
interval, exactly like a mid-charge restart. The same overlap is excluded
from the archive's session basis when the close is confirmed.

The inference is arithmetic, so it has one wrong case. A **fresh** seed — a
restart inside a cleared plug-in whose `status/current` already reports the new
epoch (e.g. `state 3 / 0`) — sits below the close for the opposite reason: its
step is genuinely measured new-epoch energy. Its first positive live reading is
below the close, so the cleared-epoch rule takes it and no trim runs; when
instead that epoch had already regrown past the close before the first charging
reading **and the run watched no two consecutive readings below it**, the
continuation rule misclassifies it (the limit below) and the trim takes real
energy off the new block's interval too, leaving the record short of the energy
drawn while its figure and list still sum to each other, so a pricing guard that
compares the two cannot see the loss. A witnessed clear is not this case: the
witness decides the boundary and the block keeps its own document.

A **cleared epoch** (#245, PR-3) is the other direction test: a block whose
first **positive live** reading is **below** the previous document's stored
close. Within one epoch the counter never falls, so the charger cleared it
between the two observations; the new epoch's energy is its whole raw close,
because the counter restarted at zero. The reading must be **positive**: the
firmware zeroes `session_energy` on a single end-of-charge payload (above), so a
fresh `0` is ambiguous — it may sit in front of a counter that never left its
epoch — and never decides the boundary by itself. A block that opens on such a
zero takes its first positive sample as that opening: below the close, the
#242 shape splits exactly as before; at or above it the direction test has no
boundary to read, but the **two-reading witness** above can supply one — a run
that read the counter below the close twice in a row saw the clear, so the
witness decides the same cleared epoch, whether the block opened on the zero or
on a positive reading. Only a block the run never watched below the close takes
the continuation path there, whose raw difference adds each Wh once (the
under-count below). A block that never supplies a positive reading has no live
opening and is decided by the continuation rule or by that same witness, neither
of which duplicates energy. No energy is duplicated either way — the close
holds the whole new epoch, the previous document ends at its own close, and
fusing writes the previous figure plus the block's close — but the _identity_
of the boundary is not provable: the witness confirms the counter was cleared,
not whether the car stayed plugged in, and a firmware clear mid-plug-in and an
unplug/replug while the bridge was down leave exactly the same stored evidence
(a prior document and a from-zero block), so no tick, journal line or field
distinguishes them. The owner's recorded decision
(`cleared_epoch_policy()`) is **split**: the block becomes its own document,
with its own id, `started_at`, `elapsed` and close, so a genuine new plug-in
never takes the old document's identity and every document is honest about the
span it covers. The exception is a block **contiguous** with the previous
document (`overlaps`/`close_start`, the #240 replug-inside-one-window shape):
there the two epochs are fused — `previous.wh + block_close`, the whole new
epoch added to the energy already recorded — because splitting them would price
the same observation window twice. That sum is exact for the two epochs it
joins, not for the whole charge: energy drawn between the previous document's
close and the clear is in neither epoch, so neither the split nor the fused
document recovers it (the residual below). A block whose first positive live
reading is at or above the close, and which the run never watched below that
close twice, is the continuation above. A **seed-derived or cached** opening —
a boot's persisted baseline, or an MQTT
snapshot-cache replay, that no live charging reading delivered — never decides
a cleared epoch: it can predate the stored close, so it cannot prove a
boundary, and the replay guard above stands.

Everything else is unchanged. A block whose run has itself read the counter
below the previous close twice in a row since that document was written is a
cleared epoch by that witness (above), whichever way its first positive reading
compares with the close. A block in which a counter reset was seen (its `wh` is
the per-tick accumulation, so the raw delta can sit below it and no merge may
lower a
figure), a carried accumulation that dropped a step the allowance called
undeliverable (its `wh` deliberately excludes that jump), and a previous
document whose close is absent — written before the field existed, or unknown,
never zero — or malformed (a non-number, NaN/inf, a negative or a bool, all
unknown) also keep the legacy tests. One journal line names a continuation:
`session <label>: counter continued from <n> Wh; block opened <m> Wh and closed
<k> Wh (<Δ> Wh since that close), wh <old> -> <new>`, with a
`; stale seed step trimmed by <x> Wh` suffix when the interval list was
corrected. One names every cleared decision:
`session <label>: counter cleared from <n> Wh; block opened <m> Wh and closed
<k> Wh; split into a new document (wh <w> Wh)` or `…; fused into the previous
document (wh <old> -> <new> Wh)`. `<m>` is `unknown` (no unit) when the block's
opening tick carried no usable `session_energy` and no positive live charging
reading ever latched; the shape decision never reads it, so the clear is decided
by the continuation rule or the witness exactly as a zero opening is. The split
line names the document the decision was compared against — the
`session recorded:` line that follows names the new document's id. The legacy
path stays silent.

`wh` is never negative and never lowered by a merge. A merged record's
intervals are concatenated in start order (one corrupt entry is dropped without
discarding the rest, and the drop is logged), and the aggregates still cover the
whole session even when the cap has folded the oldest blocks.

**Accepted limits (#229, #263, #267).** The pre-fix behaviour still covers what nothing the
bridge persists can tell apart from a new session, the continuation path adds
two under-counts of its own, and the debounced boundary adds one blind spot
(#240):

- a restored level already in the status seed, or delivered on the first
  charging tick after boot with no observed counter baseline, remains
  unjudged unless there is a timed open checkpoint. `status/current.updated_at`
  measures writes (including liveness), not when the counter was observed;
- missing capability leaves the generic bound. A long gap without fresh
  observations can still hide a phantom rise or rollback landing that fits
  what the charger could have delivered or regrown. Time since the previous
  plug-in charged does not widen the opening allowance if the bridge has a
  fresher raw reading from the unplugged period.
  A rollback the bridge did not witness is also not identified. If a
  rollback and replug overlap the previous record with no observed disconnect,
  the identity rules can still merge them into one document;
- a close without fresh, deliverable, corroborated growth cannot recover the
  missed energy. Checkpoints and the first stop observation after booting from
  an open checkpoint are not eligible. The history counter can still have
  recorded energy the interval lacks; the sessions-archive verdict discloses
  that residual when the day can be evaluated;
- with healthy observations and successful scheduled checkpoints during growing
  charge, an unclean stop can lose measured energy from a
  window of 300 s (cadence) plus the saved sample's age at checkpoint start
  and the delay in starting and committing the next checkpoint. A crash
  before the first checkpoint can lose the whole measured block so far.
  Missed observations, failed lookups or writes, downtime, and deferred
  checkpoints after an invalidated provisional merge or split can extend the
  uncovered period. The bridge cannot reconstruct energy it never
  observed before a counter clear;
- a replug that happens while the bridge is down or the charger unreachable is
  unwitnessed, so the next plug-in opens on whatever the counter says, on the
  pre-fix test: if the counter was carried and its step across the outage is
  larger than one observation window, the plug-in can still be split off as its
  own record and the cumulative's previous-session share can still over-count
  it. This limit now applies only to a previous document **without**
  provenance: once that document carries its close, the continuation rule
  writes one record holding the counter epoch's exact energy (the previous
  figure plus the raw difference), so the carried baseline is counted once
  instead of twice — but the two plug-ins are fused into that earlier document,
  which keeps its id, its earlier `started_at` and the larger `elapsed`, so
  #229's identity limit remains, without the over-count;
- after an outage, a counter the charger cleared and that the bridge then first
  observes **at or above** the previous record's stored close under-counts by
  at least that close, and by whatever the counter drew between that close and
  the clear as well: the continuation keeps the previous figure and adds only
  the raw difference since the close, so the new epoch's energy below the close
  is lost, and the energy drawn before the clear is in no document — neither
  the previous document (it ends at its close) nor the new epoch (it restarts
  at zero) can hold it. The figure is never duplicated and never below the
  previous one, but the loss is that close plus that unobserved draw, so it can
  exceed the close and nothing the bridge persists can recover it. That is the
  intended trade, and it is **not** bounded by what the pre-fix decision would
  have lost: where that decision would have split the two epochs into two
  records — the charging stopped with the vehicle absent, or the records do not
  touch — it loses nothing, and the continuation
  fuses them into one document of the earlier figure plus the raw difference,
  with the new epoch's energy below the close gone from `wh` and, when the seed
  that opened it already sat below the close, trimmed from the interval list
  too (above), leaving the record short of the drawn energy. A previous
  document **without** provenance keeps the older limit: a cleared counter that
  regrew to within one observation window of that document's figure merges into
  it, and the previous record's energy is then lost. Reaching it needs an
  outage at least as long as the previous figure divided by the charger's power
  (so the cleared counter can climb back), and then a coincidence of width
  equal to the window divided by that figure. A clear this run itself watched is
  decided by the policy either way: by its first **positive** live reading when
  that sits below the close, or by the two-reading witness when the new epoch
  had already regrown past it (above). This residual is therefore the
  **unwitnessed** shape — the bridge was down, or the counter was only ever
  observed at or above the close. A clear seen
  on a **single** tick does not arm that two-reading witness (the debounce
  above), so it takes the unobserved direction test — split when its first
  **positive** live reading is below the close, and the continuation above when
  that epoch regrew past it (the raw difference is added, and the new epoch's
  energy below the close is lost). A block that opens on a fresh `0` and then
  recovers into the previous epoch, with no two consecutive readings below the
  close to witness it, belongs to the same residual: the zero cannot
  decide the boundary (the firmware zeros one payload), so the first positive
  sample — at or above the close — takes the continuation and the new epoch's
  energy below the close is lost; reading that zero as a boundary would instead
  duplicate the previous document's whole figure;
- a cleared epoch whose boundary no observation covered is **split** (the
  recorded policy, above): a genuine mid-plug-in firmware clear therefore writes
  two documents rather than one — #245's row-1 amendment — with each document
  holding its own epoch's energy and neither duplicating nor lowering the other.
  The two documents' total is then short only by the energy drawn between the
  previous close and the clear, which no document can hold (the residual
  above). That is the cost of the policy: the plug-in's identity is split where
  it could not be proved, in exchange for never fusing a genuine new plug-in
  into the old id and span. Where the block
  is contiguous the two epochs fuse instead, so a replug inside one observation
  window cannot price the window twice. A **boot mid-block** puts the energy
  drawn between the previous close and the boot's first live reading into `wh`
  (via the raw difference) and into no interval, so the document total is exact
  while the interval list can be short — the web's guard then pro-rates the
  aggregate when the shortfall exceeds its band. A _fused_ record whose
  boot-truncated earlier epoch the legacy `max` then dropped is restored to the
  journal's recorded figure by `--epoch-partial` (below) and keeps exactly this
  shape: the total exact, the cost and the within-day attribution pro-rated;
- a scoped continuation (a carried record's `wh` below its close) followed by a
  block in which a counter reset is seen keeps the legacy `max`, which can
  under-count twice over: its figure is the earlier document's — already short
  of that document's own close by the carried excess — and the block's own
  measured growth can be dropped as well, because its per-tick accumulation is
  measured from the current plug-in and need not exceed the earlier figure. A
  witnessed clear no longer takes that path — the witness decides the boundary
  and the policy writes the new epoch (above) — so the legacy `max` keeps an
  earlier document's error only on the shapes the reset fact still excludes
  (below), where the merge adds just the raw difference since the close and a
  preserved under-count is never amplified into an over-count;
- a false carried reading — the previous figure is tiny, so the replug's first
  poll has already outgrown it before the clear is seen — under-counts by at
  most that figure, and so by no more than one poll;
- a disconnect observed in only one snapshot — a coalesced backlog while a
  worker is blocked, or a replug inside one observation window — is not acted
  on, so the plug-in continues and its energy stays in one record; when the
  charger carried its counter across such a replug, that fused record's `wh` is
  the cumulative, the #229 shape for that one instance.

The archive's day verdicts are unaffected either way — they use the per-tick
interval basis, which never saw the over-count.

The last charging tick's `elapsed` is used, or the transition tick's value if
the charging timer was unavailable or zero and the transition tick has a
positive timer. The energy follows the raw-close rules above.
A fresh rise refused for disagreement or missing lifetime evidence logs once
as `close tick not credited: session_energy +<S> Wh but total_energy …`.
A rise outside the allowance instead logs
`close tick not credited: +<S> Wh in <gap> is not energy the charger could deliver`.
A matching step that history rejected logs
`close tick not credited: history rejected the total_energy step of +<T> Wh`.
Zeroed, unchanged, falling, missing or cached session readings do not log a
refusal. A failed session write is kept in memory and retried at the
start of the next status tick. Failed polls (charger offline) are skipped, so
they never look like the end of a session. At startup `state`, `total_energy`,
`session_energy` and `elapsed` are seeded from `status/current`; if there is no
usable seed, the first successful poll only establishes state.

`status/current` also carries `elapsed` and `pilot` (amps). The per-sensor
temperatures no longer reach it (#159): they are parsed from the live
`/status` reply for the health gate only.

### Maintenance: repairing legacy session energy

`pi/repair_session_wh.py` is the owner-run repair for the eight ways a stored
session `wh` can misstate a record's own energy. All eight modes are dry-run by
default, `--apply` is the only write mode, and each writes only the `wh`
field of the documents it selects — except `--restart-dropped`, which also
writes `intervals` because the energy it restores is anchored to journalled
instants, and `--outage-unticked`, which also writes the one interval the
journalled outage step belongs to.

Its sibling `pi/repair_day_split.py` uses different evidence: the charger's
lifetime-counter history meters and a closed window of session totals and
endpoints, not a journal entry or an energy-complete interval list.

In all eight modes, `open: true` takes precedence over every eligibility check.
The tool reports the document as `open` and never writes it, even with `--apply`.

**The legacy undercount (#195).** Sessions whose `wh` carries only the last
counter epoch's cumulative while their interval list is energy-complete (live
examples: 15956 Wh against a list summing 48038). The web's guard refuses to
price such a list — the session falls back to pro-rating a bounded
undercount — so the repair sets `wh` to the interval sum. Run it when that
pre-#195 population shows up (the undercount shows as the coverage
disclosure or `intervals-short`-style pricing). A record written since #195
never needs _that_ repair — the bridge's aggregate reconciles with its
interval list by construction — and the tool enforces the charter itself: it
repairs only sessions whose `ended_at` is **strictly before** `--before`,
which defaults to `2026-11-20T18:41:52Z`, the instant the Pi restarted onto
the #195 bridge. After the `open` check, sessions with no parseable `ended_at`
and sessions closed at or after the bound are skipped as `after-bound` and
never written.

```bash
# Always dry-run first (the default) and read the table it prints.
pi/.venv/bin/python pi/repair_session_wh.py
# Then write — only the wh field of the documents the criteria select.
pi/.venv/bin/python pi/repair_session_wh.py --apply
# Narrow the era further if wanted: --before takes any ISO-8601 instant
# (a malformed one is a usage error, exit 2, before anything is read).
pi/.venv/bin/python pi/repair_session_wh.py --before 2026-11-18T00:00:00Z
```

The legacy mode first reports any document with `open: true` as `open` and
never writes it. For every other document, repair requires: `wh` is a finite
number ≥ 0,
`intervals` is a non-empty list, every entry is usable (finite positive
`wh`, both endpoints parseable, start < end),
`sum(intervals) > wh + max(250 Wh, 2%·wh)` — the same tolerance the web's
guard uses, so a repaired document reconciles by construction — and its
`ended_at` is strictly before the era bound. Everything else is classified
for the report and left alone: `reconcile` (already within the band),
`after-bound` (not strictly before the bound — missing or malformed
`ended_at`, and every post-#195 close), `intervals-short` (a restart left
energy in the aggregate and in no interval — `wh` is the better figure),
`no-intervals`, `unusable-intervals` and `bad-wh`. The decision is pure
logic (`pi/session_wh_repair.py`, unit-tested), the tool writes no Firestore
field but `wh`, and it is idempotent: once `wh` equals the interval sum the
document reconciles, so a rerun writes nothing.

**Why the bound.** The criteria alone cannot tell a pre-#195 undercount from
the "reset-to-exactly-0" resume corner written by the bridges between #195
and the #212 continuity fix
([../ARCHITECTURE.md](../ARCHITECTURE.md) §4): there the interval list
legitimately exceeds `wh` — a bounded undercount, never an overcount, and
`wh` is the better figure — and repairing it would write a double-counting
sum the web guard would then happily price. The bound is the **second
fence, not the only one**: sessions closed by the post-fix bridge reconcile
by construction and are never repairable anyway. Same-day pre-fix closes
before the restart instant pass the era check; `open: true` still takes precedence.

**The carried over-count (#229) — `--carried`.** A record written by a bridge
before #229 can carry the previous session's energy: the charger did not
clear its counter across the plug-in boundary, so the cumulative
`session_energy` the record closed with includes the whole previous charge.
Seven such records exist (issue #229, DoD 2). They are **not** a legacy-mode
case: their interval lists are short of `wh` — a bridge restart and a charger
outage left energy unticked, or the over-count lives in `wh` alone — so the
default mode files them `intervals-short` and never touches them, whatever
`--before` says. The carried mode names each record together with its
evidence:

```bash
CARRIED="1793445062=12197.2/12194.7,1793541882=7237.31/7226.82,1795281665=14890.8/2629.64,\
1795341292=14893.5/14890.8,1795443319=7323.35/7320.45,1795512899=11390.1/11143.5,\
1795687051=15923.2/15285.9"

# Always dry-run first (the default) and compare every row with the table below.
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --carried "$CARRIED"
# Then write — only the wh field of the rows whose verdict is "write".
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --apply --carried "$CARRIED"
```

Each target is `ID=ORIGINAL/BASELINE`; the three parts may carry surrounding
whitespace (the figures always could, so `5 = 100/5` is accepted as session
`5`). The flag repeats and one argument may list several comma-separated
targets, so the seven-record invocation is a single paste; a malformed target,
an id with whitespace or `/` inside it, a non-number, a baseline that is not
positive and below the original, or the same session named twice is a usage
error (exit 2, before anything is read).

- **ORIGINAL** is the `wh` on the **last** `session recorded: <id> (<wh:g> Wh)`
  line the journal holds for that record. The bridge logs that line on every
  successful session write, not only when it closes a plug-in — 1795281665
  has two, the second written after a bridge restart rewrote the record — so
  the last one is the record's closing figure. It is the only evidence the
  repair has, and it is what the comparison is made at: the journal prints
  `%g` (six significant digits), so both sides are formatted that way, and a
  stored float carrying binary noise (`14890.800000000001`) is the same
  evidence as the logged `14890.8`.
- **BASELINE** is the previous record's closing `wh` as **its own last
  `session recorded` line shows it before any repair** — the energy this
  session did not itself deliver. Read it from the journal, never from the
  console: after `--apply` the console holds the corrected figure (1795281665
  reads 12261.16), and re-deriving 1795341292's baseline from it would propose
  2632.34 Wh instead of 2.7. Both figures are the journal's
  six-significant-digit renderings, the precision the dry run matches at.
- The written `wh` is `ORIGINAL - BASELINE`.

**Evidence-tied and idempotent.** A named id with no document is `missing`.
A document with `open: true` is `open` before comparing `wh`. Otherwise, a
document whose `wh` still equals ORIGINAL at journal precision is `write`, one
already carrying the corrected figure is `already-corrected`, and one
carrying anything else is `changed`. Only `write` rows are written. That match,
not a `wh <= baseline` test, is what makes every rerun a no-op: 1795281665 is
corrected to 12261.16 Wh against a 2629.64 Wh baseline, so a rerun under such
a test would subtract again.

The dry run prints, per named record: the stored `wh` (raw, as Firestore
returned it), the interval sum, the baseline, the evidenced original, the
proposed `wh` and the verdict. The interval sum is a **cross-check only**
here. For 1795281665 it reads about 5.3 kWh against an own energy of about
12.26 kWh, and this mode was run on the premise that a bridge restart and a
charger outage had left about 6.9 kWh unticked. **That premise was unsound:**
the 6.9 kWh was a stale counter restore, not energy, so the sum — not the
carried aggregate — is that record's own energy. `--stale-restore` (below)
now writes the interval sum to it. `--before` does not apply to these records:
they closed long after that bound.

The evidenced table (issue #229 — own energy = recorded `wh` − baseline):

| record id  | recorded `wh` | baseline | written `wh` |
| ---------- | ------------- | -------- | ------------ |
| 1793445062 | 12197.2       | 12194.7  | 2.5          |
| 1793541882 | 7237.31       | 7226.82  | 10.49        |
| 1795281665 | 14890.8       | 2629.64  | 12261.16     |
| 1795341292 | 14893.5       | 14890.8  | 2.7          |
| 1795443319 | 7323.35       | 7320.45  | 2.9          |
| 1795512899 | 11390.1       | 11143.5  | 246.6        |
| 1795687051 | 15923.2       | 15285.9  | 637.3        |

1795281665's 12261.16 is the carried mode's figure, not the record's final
one: #266's stale-restore analysis (below) shows the 6.9 kWh was a stale
counter restore, and that mode writes **5335.279** instead.

**Procedure** (on the Pi, as the owner):

1. Dry run the seven-record invocation above and compare every row's proposed
   `wh` with the table. If any row does not read `write`, stop and check its
   verdict before proceeding.
2. Run the same invocation with `--apply`. Only the `wh` field of the `write`
   rows changes; the interval lists and every other field stay exactly as
   they were. That run ends with the outcome — how many writes landed, how
   many failed and how many rows were skipped — rather than the plan it
   started from; a rejected write prints `FAILED sessions/<id>` and exits 1,
   leaving the rows that did land `already-corrected` for the re-run below.
3. Re-run the dry run: every id must now report `already-corrected` and the
   summary `0 to write`. That is the idempotency check, and the proof no row
   will be written twice.
4. Check History: session energy attributed to 24 Nov falls by about 11.1 kWh
   — 1795512899 reads 246.6 Wh where it read 11390.1. The day bar still prints
   the recorded day meter; this repair changes session records, not meter
   readings. The settled Day summary now shows the positive meter adjustment
   (see H.3a in [Validation](../docs/VALIDATION.md)) because the priced
   sessions account for less energy than the day document holds. The
   bridge-side `gap_wh` verdicts use the per-tick basis, which never saw the
   over-count, and do not drive the History line.

**The epoch-only under-count (#242) — `--epoch-only`.** The inverse defect:
the stored `wh` holds only the **later** counter epoch's cumulative while the
interval list still holds every epoch. The live record is
`sessions/1795538823`, closed 26 Nov 2026 09:07:07Z. Its list holds two blocks
with an idle gap between them — the first opened 24 Nov 16:47:03Z and closed
17:16:03Z, the second opened 26 Nov 00:50:14Z (25 Nov 17:50 MST): `wh`
15285.94 against intervals summing **16173.6263** (887.6863 Wh for the earlier
block, then the later block's 15285.94). A counter cleared in that gap while
the record continued leaves exactly this shape; a bridge boot in the idle gap
is a known reproducer (PR #246's W3), not a journalled event for this record.
Issue #242 records the later block's cleared opening (`baseline 0 Wh`) but no
boot line between the blocks and leaves same plug-in versus an unobserved
replug open — corroborate the cleared-counter opening in the journal before
relying on that history. The merge that wrote this record was the legacy
`max(wh)` rule (pre-#245; the record carries no stored close for the
continuation rule to use), so the newer block's cumulative is the document's
figure and the earlier epoch's energy survives in the interval list alone. The
list then fails the web guard — it exceeds `wh` by 887.69 Wh, past
`max(250 Wh, 2%·wh)` = 305.7 — so the session prices its aggregate pro-rata
and under-counts the earlier block. Seven
carried records needed the opposite repair; this one needs the interval sum
written to `wh`.

```bash
# Always dry-run first (the default) and compare the row with the table below.
pi/.venv/bin/python pi/repair_session_wh.py --epoch-only 1795538823=15285.9/887.686
# Then write — only the wh field of the rows whose verdict is "write".
pi/.venv/bin/python pi/repair_session_wh.py --apply --epoch-only 1795538823=15285.9/887.686
```

Each target is `ID=ORIGINAL/PRIOR`. The grammar is the carried mode's: the
three parts may carry surrounding whitespace, an id with whitespace or `/`
inside it is rejected, the flag repeats and one argument may list several
comma-separated targets, and a malformed target, a non-number or a figure
that is not finite and positive is a usage error (exit 2, before anything is
read). The mode is **mutually exclusive with `--carried`**: one invocation
repairs one kind of defect.

- **ORIGINAL** is the `wh` on the last `session recorded: <id> (<wh:g> Wh)`
  line — the later epoch's cumulative, which is also the last interval's
  energy in the document. **PRIOR** is the earlier epoch's figure: the sum of
  every interval **before** the last one, as the journal recorded it. Both are
  compared at the journal's own precision (`%g`, six significant digits).
  A prior larger than the original is allowed by the grammar (the figures are
  named evidence, not an ordering); the document's shape checks are what tie
  them to the record.
- The document must still be that exact shape: at least two usable,
  non-overlapping intervals in start order, the last one equal to ORIGINAL,
  the earlier ones summing to PRIOR, and the total exceeding the **stored**
  `wh` by more than `max(250 Wh, 2%·stored wh)` — the excess and band
  `web/js/cost.js` itself computes, from the stored figure rather than the
  journal-rounded ORIGINAL. When that band already covers the list the web
  prices it, so `wh` is not the under-count and the verdict is
  `not-epoch-only`.
- The written `wh` is the **exact interval sum** — 16173.6263 here.

**Evidence-tied and idempotent.** The verdicts, in precedence order: `missing`
(no such document); `open` (`open: true`, before any eligibility check);
`already-corrected` (the stored `wh` already equals the
interval sum at journal precision — the rerun state); `not-epoch-only` (the
interval list or the evidenced figures do not match the shape, so no write
could repair it); `changed` (the stored `wh` no longer equals ORIGINAL);
`not-epoch-only` again when the list already sits inside the web band of the
stored figure (the web prices it, so no write is owed); and only then `write`.
The band test follows `changed` deliberately: a stored figure that has moved is
reported as changed however near the list it now sits. Nothing outside `write`
is ever written, so a second run proposes nothing.

The dry run prints, per named record: the stored `wh` (raw, as Firestore
returned it), the interval sum, the prior, the evidenced original, the
proposed `wh` and the verdict. For the live record:

```
session              verdict               stored wh     int. sum      prior   original  proposed wh
----------------------------------------------------------------------------------------------------
1795538823           write                  15285.94     16173.63     887.69   15285.90     16173.63
```

| record id  | recorded `wh` (ORIGINAL) | prior (earlier epoch) | interval sum = written `wh` |
| ---------- | ------------------------ | --------------------- | --------------------------- |
| 1795538823 | 15285.9                  | 887.686               | 16173.63                    |

`--before` does not apply to these records: this one closed long after that
bound (the legacy mode files it `after-bound`).

**Procedure** (on the Pi, as the owner):

1. Dry run the command above and compare every figure with the table. The row
   must read `write`; otherwise stop and check its verdict before proceeding.
2. Run the same command with `--apply`. Only the `wh` field changes; the
   interval list, `elapsed`, the span and `counter_close_wh` stay exactly as
   they were. The update is conditioned on the document version the run
   classified, so a bridge close or merge in between makes it fail rather than
   overwrite newer evidence. A rejected or precondition-failed write prints
   `FAILED sessions/<id>` and exits 1; re-run the dry run to re-classify
   before retrying.
3. Re-run the dry run: the row must read `already-corrected` and the summary
   `0 to write`. That is the idempotency check.
4. Check History: the record now prices per interval instead of pro-rating
   its aggregate, so the 887.6863 Wh earlier block is priced again on 24 Nov
   (its 16:47–17:16Z interval is 09:47–10:16 MST, inside that local day), and
   it is the later 15285.94 Wh block that splits at the 25→26 Nov local
   midnight (00:50–09:07Z on 26 Nov is 17:50 on 25 Nov to 02:07 on 26 Nov
   MST) — `history/<date>` follows the Pi's local calendar, as every interval
   does.

**The split post-clear epoch (#255) — `--epoch-suffix`.** The same merge's
other shape: a counter **cleared** in an idle gap whose post-clear epoch then
**continued across a pause on the carried counter**. The record closed once per
block and the pre-#245 `max(wh)` kept the last block's cumulative, so the stored
`wh` is the post-clear epoch's closing cumulative while the earlier epoch sits
in the interval list before it. The live record is `sessions/1795978254`,
closed 30 Nov 2026 23:59:59Z; `wh` 9211.117, `elapsed` 18162, three intervals:

| interval | span (UTC)               | energy      | counter                                                                                 |
| -------- | ------------------------ | ----------- | --------------------------------------------------------------------------------------- |
| iv1      | 29 Nov 18:50:51–20:59:16 | 3951.91 Wh  | epoch 1, opened on a cleared counter (`baseline 0 Wh`)                                  |
| iv2      | 30 Nov 14:22:27–19:25:04 | 9210.577 Wh | epoch 2, opened on a cleared counter after the 17.39 h idle gap                         |
| iv3      | 30 Nov 23:59:48–23:59:59 | 0.54 Wh     | epoch 2's second block, opened 4.58 h later on the carried counter (`baseline 9211 Wh`) |

The list sums **13163.027**, and the guard's excess (3951.91 Wh) is past
`max(250 Wh, 2%·9211.117)` = 250, so the session prices its aggregate pro-rata
and under-counts epoch 1. The epoch boundary is **iv1 │ iv2**: iv2 and iv3 are
**one** counter epoch, observed as two blocks.

The journal (UTC, the bridge's own timestamps) fixes both figures:

```
11-29T18:50:51Z  interval opened: baseline 0 Wh             epoch 1 opens cleared
11-29T20:59:16Z  session recorded: 1795978254 (3951.91 Wh)  epoch 1 closes — PRIOR
11-30T00:39:23Z  bridge started                             three boots in the 17.39 h
11-30T02:12:06Z  bridge started                             idle gap; the vehicle
11-30T14:00:30Z  bridge started                             stayed plugged in
11-30T14:22:27Z  interval opened: baseline 0 Wh             epoch 2 opens cleared — the boundary
11-30T19:25:04Z  session recorded: 1795978254 (9210.58 Wh)  epoch 2, block A closes
11-30T23:59:48Z  interval opened: baseline 9211 Wh          block B opens carried, not cleared
11-30T23:59:59Z  session recorded: 1795978254 (9211.12 Wh)  block B closes — ORIGINAL
12-01T00:00:00Z  vehicle gone: the plug-in ended
```

**Characterisation (#255 AC1): a counter clear whose post-clear epoch was
itself split.** The two-interval tail is a _continuation_, not a second clear:
block B opens on `baseline 9211 Wh`, the cumulative block A closed at (9210.58),
where a cleared counter opens on `0`.

```bash
# Always dry-run first (the default) and compare the row with the table below.
pi/.venv/bin/python pi/repair_session_wh.py --epoch-suffix 1795978254=9211.12/3951.91
# Then write — only the wh field of the rows whose verdict is "write".
pi/.venv/bin/python pi/repair_session_wh.py --apply --epoch-suffix 1795978254=9211.12/3951.91
```

Each target is `ID=ORIGINAL/PRIOR`; the grammar is the epoch-only mode's
(whitespace tolerated, an id with whitespace or `/` rejected, comma lists and
repeated flags, a malformed or non-positive figure a usage error, exit 2 before
anything is read). The mode is **mutually exclusive with `--carried` and
`--epoch-only`**: one invocation repairs one kind of defect.

- **ORIGINAL** is the `wh` on the **last** `session recorded: <id> (<wh:g> Wh)`
  line — the post-clear epoch's closing cumulative, which is also the sum of the
  trailing run's intervals. Here the line prints 9211.12; the document stores
  9211.117. **PRIOR** is the **earlier** epoch's own line — 3951.91. The
  intermediate line (9210.58) is **intra-epoch corroboration**
  (9210.577 + 0.54 = 9211.117), not a figure to name. Both are compared at the
  journal's own precision (`%g`, six significant digits).
- The document must still be the evidenced shape: at least three usable,
  non-overlapping intervals in start order; **exactly one** split `k` (with
  `1 ≤ k ≤ n−2`) whose trailing intervals sum to ORIGINAL and whose leading
  intervals sum to PRIOR, both at journal precision; the stored `wh` equal to
  ORIGINAL; and the total exceeding the **stored** `wh` by more than
  `max(250 Wh, 2%·stored wh)`, the band the web guard itself computes. The
  trailing run is then two or more intervals: a one-interval tail is the
  epoch-only shape and stays in that mode (for this record `--epoch-only`
  refuses — see below). The three journal-evidenced refusals are no split
  (`not-epoch-suffix`), more than one split (`ambiguous-boundary`, real only for
  sub-granularity intervals), and a list already inside the web band of the
  stored figure (`not-epoch-suffix` — the web prices it, so no write is owed).
- The written `wh` is the **exact interval sum** — 13163.027 here.

**Evidence-tied and idempotent.** The verdicts, in precedence order: `missing`
(no such document); `open` (`open: true`, before any eligibility check);
`already-corrected` (the stored `wh` already equals the
interval sum at journal precision — the rerun state); `ambiguous-boundary`
(more than one split matches); `not-epoch-suffix` (the interval list or the
evidenced figures do not match the shape); `changed` (the stored `wh` no longer
equals ORIGINAL); `not-epoch-suffix` again when the list already sits inside the
web band of the stored figure; and only then `write`. The shape is judged before
the stored figure deliberately: a document that is not the evidenced shape is
reported as such even when its `wh` has also moved. Nothing outside `write` is
ever written, so a second run proposes nothing.

The dry run prints, per named record: the stored `wh` (raw, as Firestore
returned it), the interval sum, the prior, the evidenced original, the proposed
`wh`, the verdict and the **selected run** — its interval count and the instant
it begins, the boundary to tie to the journal's `baseline 0 Wh` line (`-` when
no run matched). For the live record:

```
session              verdict               stored wh     int. sum      prior   original  proposed wh                        tail
--------------------------------------------------------------------------------------------------------------------------------
1795978254           write                  9211.117     13163.03    3951.91    9211.12     13163.03 2 from 2026-11-30T14:22:27Z
```

| record id  | recorded `wh` (ORIGINAL) | prior (earlier epoch) | tail              | interval sum = written `wh` |
| ---------- | ------------------------ | --------------------- | ----------------- | --------------------------- |
| 1795978254 | 9211.12                  | 3951.91               | 2, from 14:22:27Z | 13163.03                    |

`--before` does not apply to these records: this one closed long after that
bound (the legacy mode files it `after-bound`). **Why `--epoch-only` refuses
it:** that mode expects the last interval alone to equal ORIGINAL and every
earlier interval to sum to PRIOR; here the last interval is 0.54 and the
evidenced run is two intervals, so its dry run prints `not-epoch-only`, exit 0,
nothing written. The evidence test is not widened for #255 — this is a separate
mode.

**Procedure** (on the Pi, as the owner):

1. Dry run the command above and compare every figure with the table. The row
   must read `write`, `2 from 2026-11-30T14:22:27Z`. If the verdict or tail
   differs, stop and investigate before proceeding.
2. Run the same command with `--apply`. Only the `wh` field changes; the
   interval list, `elapsed`, the span and `counter_close_wh` stay exactly as
   they were. The update is conditioned on the document version the run
   classified, so a bridge close or merge in between makes it fail rather than
   overwrite newer evidence. A rejected or precondition-failed write prints
   `FAILED sessions/<id>` and exits 1; re-run the dry run to re-classify
   before retrying.
3. Re-run the dry run: the row must read `already-corrected` and the summary
   `0 to write`. That is the idempotency check.
4. Check History: the record now prices per interval. 29 Nov prices iv1 —
   18:50–20:59Z is 11:50–13:59 MST — at 3951.91 Wh; 30 Nov prices iv2
   (14:22–19:25Z is 07:22–12:25 MST) at 9210.577 Wh and iv3
   (23:59:48–23:59:59Z is 16:59 MST) at 0.54 Wh. The earlier 3951.91 Wh
   under-count on 29 Nov disappears.

**A boot-truncated earlier epoch (#254) — `--epoch-partial`.** The merge's
third shape: the stored `wh` is the **later** epoch's own energy, but the
earlier epoch was **boot-truncated** — the bridge restarted mid-charge, so the
interval list holds only the part measured after the last boot, while the
journal recorded that epoch's full cumulative at its close. The live record is
`sessions/1795224371`, closed 21 Nov 2026 13:40:51Z; `wh` 16368.62, `elapsed`
31926, two intervals:

| interval | span (UTC)               | energy      | counter                                                     |
| -------- | ------------------------ | ----------- | ----------------------------------------------------------- |
| iv1      | 21 Nov 03:49:11–04:15:28 | 828.364 Wh  | epoch 1, the part measured after the second mid-charge boot |
| iv2      | 21 Nov 04:48:43–13:40:51 | 16368.62 Wh | epoch 2, opened on a cleared counter (`baseline 0 Wh`)      |

The list sums **17196.984**. Epoch 1 opened on a cleared counter at 01:26:07Z
and closed at its **full cumulative 5211.95 Wh**, so the record's own energy
is **5211.95 + 16368.62 = 21580.57**. The list is short by 4383.586 Wh — the
energy epoch 1 drew between its cleared opening and the last boot's first
measured interval (5211.95 − 828.364) — and epoch 2 opened cleared at
04:48:43Z with no `vehicle gone` between, so the pre-#245 merge fused both
epochs into one id with `max(wh)` and kept epoch 2's figure.

The journal (UTC, the bridge's own timestamps) fixes both figures:

```
11-21T01:26:07Z  interval opened: baseline 0 Wh             epoch 1 opens cleared
11-21T01:41:54Z  bridge started; interval opened: baseline 485 Wh   first mid-charge boot
11-21T03:49:11Z  bridge started; interval opened: baseline 4405 Wh  second boot; iv1 starts here
11-21T04:15:28Z  session recorded: 1795224371 (5211.95 Wh)  epoch 1 closes — PRIOR
11-21T04:48:43Z  interval opened: baseline 0 Wh             epoch 2 opens cleared
11-21T13:40:51Z  session recorded: 1795224371 (16368.6 Wh)  epoch 2 closes — ORIGINAL
11-21T15:40:57Z  interval opened: baseline 0 Wh             the next plug-in
```

**Why `--epoch-only` refuses it:** that mode expects the earlier intervals to
sum to PRIOR; here they sum to 828.364, far below the journal's 5211.95 (the
shortfall is exactly what the boots left unmeasured), so its dry run prints
`not-epoch-only`, exit 0, nothing written. The evidence test is not widened
for #254 — this is a separate mode.

**The evidence source and the non-tautology (#254 AC1):** PRIOR is the
journal's `session recorded` cumulative at the earlier epoch's close, which is
that epoch's own energy because the epoch's opening is journaled on a cleared
counter (`baseline 0 Wh`, 01:26:07Z). ORIGINAL is the later epoch's own energy
for the same reason (`baseline 0 Wh`, 04:48:43Z), so adding them does not
double count. The target cannot be produced from the document: its earlier
intervals sum to **less** than PRIOR — which is precisely why `--epoch-only`
refuses — while a document whose earlier intervals _do_ sum to PRIOR is
refused by this mode and belongs to `--epoch-only`. The issue's premise that
"the earlier epoch's first observation was a non-zero baseline" holds only for
the bridge's last boot; the epoch's cleared opening is journaled.

```bash
# Always dry-run first (the default) and compare the row with the table below.
pi/.venv/bin/python pi/repair_session_wh.py --epoch-partial 1795224371=16368.6/5211.95
# Then write — only the wh field of the rows whose verdict is "write".
pi/.venv/bin/python pi/repair_session_wh.py --apply --epoch-partial 1795224371=16368.6/5211.95
```

Each target is `ID=ORIGINAL/PRIOR`; the grammar is the epoch modes' (whitespace
tolerated, an id with whitespace or `/` rejected, comma lists and repeated
flags, a malformed or non-positive figure a usage error, exit 2 before
anything is read). The mode is **mutually exclusive with `--carried`,
`--epoch-only` and `--epoch-suffix`**: one invocation repairs one kind of
defect.

- **ORIGINAL** is the `wh` on the **last** `session recorded: <id> (<wh:g> Wh)`
  line — the later epoch's own energy, which is also the last interval's
  energy in the document. Here the line prints 16368.6; the document stores
  16368.62. **PRIOR** is the **earlier** epoch's recorded cumulative at its
  close — 5211.95. Both are compared at the journal's own precision (`%g`, six
  significant digits).
- The document must still be the evidenced shape: at least two usable,
  non-overlapping intervals in start order; the last interval equal to
  ORIGINAL; the earlier intervals summing **strictly below** PRIOR (a sum
  equal to PRIOR is the epoch-only shape, a sum above it means the list
  carries more than the journal recorded); the stored `wh` equal to ORIGINAL;
  and the proposed figure outside the **stored** `wh`'s web band,
  `max(250 Wh, 2%·stored wh)`, the band the web guard itself computes.
- The written `wh` is **PRIOR plus the last interval's energy** — 21580.57
  here.

**Evidence-tied and idempotent.** The verdicts, in precedence order: `missing`
(no such document); `open` (`open: true`, before any eligibility check);
`already-corrected` (the stored `wh` already equals PRIOR
plus the last interval at journal precision — the rerun state);
`not-epoch-partial` (the interval list or the evidenced figures do not match
the shape: earlier sum at or above PRIOR, last interval not ORIGINAL, fewer
than two intervals, an unusable entry or an overlap); `changed` (the stored
`wh` no longer equals ORIGINAL); `not-epoch-partial` again when the proposed
figure already sits inside the stored figure's web band (the correction is not
owed); and only then `write`. The shape is judged before the stored figure
deliberately: a document that is not the evidenced shape is reported as such
even when its `wh` has also moved. Nothing outside `write` is ever written, so
a second run proposes nothing.

The dry run prints, per named record: the stored `wh` (raw, as Firestore
returned it), the interval sum, the prior, the evidenced original, the
proposed `wh` and the verdict. For the live record:

```
session              verdict               stored wh     int. sum      prior   original  proposed wh
----------------------------------------------------------------------------------------------------
1795224371           write                  16368.62     17196.98    5211.95   16368.60     21580.57
```

| record id  | recorded `wh` (ORIGINAL) | prior (earlier epoch) | interval sum | written `wh` |
| ---------- | ------------------------ | --------------------- | ------------ | ------------ |
| 1795224371 | 16368.6                  | 5211.95               | 17196.98     | 21580.57     |

`--before` does not apply to these records: this one closed long after that
bound (the legacy mode files it `after-bound`).

**The stated residual.** The write leaves the interval list **4383.586 Wh
short** of the corrected total (17196.984 against 21580.57), past the band of
431.61, so the web's guard keeps pro-rating the aggregate over the record's
span rather than pricing per interval — the boot-mid-block shape the accepted
limits above already list. The document's **energy total is exact** — to the
journal's own 0.01 Wh. Its **cost** is exact under a flat rate; under a rate
schedule the web prices that total as one constant-power span (the pricer's
own pro-rated approximation), so the cost carries the same time-attribution
uncertainty as the day figures. That is stated, not hidden: the repair's job
is the record's own energy, and the unmeasured energy's instant is unknown by
construction.

**Procedure** (on the Pi, as the owner):

1. Dry run the command above and compare every figure with the table. The row
   must read `write`; otherwise stop and check its verdict before proceeding.
2. Run the same command with `--apply`. Only the `wh` field changes; the
   interval list, `elapsed`, the span and `counter_close_wh` stay exactly as
   they were. The update is conditioned on the document version the run
   classified, so a bridge close or merge in between makes it fail rather than
   overwrite newer evidence. A rejected or precondition-failed write prints
   `FAILED sessions/<id>` and exits 1; re-run the dry run to re-classify
   before retrying.
3. Re-run the dry run: the row must read `already-corrected` and the summary
   `0 to write`. That is the idempotency check.
4. Check History: the record now prices its exact 21580.57 Wh, pro-rated over
   the span 20 Nov 18:26 MST → 21 Nov 06:40 MST (01:26–13:40Z), instead of
   16368.62 Wh — 21.58 kWh where it read 16.37. Because the list stays short
   past the band, the day figures follow the pro-rata split of the corrected
   total, and the 4383.586 Wh residual is attributed by time rather than
   measured; the record's energy total is exact, and its cost is the pro-rated
   figure for that total.

**A mid-charge restart's dropped blocks (#264) — `--restart-dropped`.** The
inverse defect of every mode above: these records **reconcile** — their `wh`
is the sum of the intervals the post-restart process wrote — and are missing
whole charging blocks whose energy the journal names exactly. The open block
lived only in memory, so a bridge restart mid-charge dropped it from the
record; the charger's `session_energy` counter kept its energy, and the first
tick after the restart journals `interval opened: baseline <N> Wh` with N
that counter's figure. The next reopen's baseline makes each block's energy
the difference, the block's open is the journalled `interval opened` instant
and its end is the previous process's systemd stop. Four records (issues
#263, #264):

| record id    | dropped block(s), UTC                                                                            | energy                       | stored `wh` | written `wh` |
| ------------ | ------------------------------------------------------------------------------------------------ | ---------------------------- | ----------- | ------------ |
| `1796411787` | 4 Dec 19:16:22 → 5 Dec 00:52:51                                                                  | 10461 Wh                     | 25357.21    | 35818.21     |
| `1796172049` | 2 Dec 00:40:45 → 01:50:36                                                                        | 2128 Wh                      | 17208.178   | 19336.178    |
| `1794770213` | 17 Nov 01:19:37 → 02:23:32                                                                       | 1963 Wh                      | 48037.967   | 50000.967    |
| `1792959192` | 25 Oct 20:13:12 → 22:38:39; 26 Oct 00:27:19 → 01:55:17; 01:55:19 → 02:37:39; 02:37:40 → 03:28:58 | 4475 + 2676 + 1288 + 1560 Wh | 46436.673   | 56435.673    |

`1792959192`'s first block opened before the journal's first entry (the
machine rebooted mid-charge at 22:38:39Z), so its start is the record's own
stored `started_at` — the target names it with the literal token
`started_at`. Its later blocks are the four restarts' chain: each reopen
baseline less the previous one (2676 − 0, 3964 − 2676, 5524 − 3964) is that
block's energy, and `session recorded: 1792959192 (9139.08 Wh)` at 05:27:54Z
is the charger's cumulative for the 00:27:19Z epoch — the three dropped
blocks' 5524 Wh plus the roughly 3.6 kWh drawn after the last restart (the
stored 03:29:00 → 05:27:54Z interval itself carries 3629.926 Wh) — not the
post-restart energy alone.

```bash
RESTART="1796411787=2026-12-04T19:16:22Z..2026-12-05T00:52:51Z/10461,\
1796172049=2026-12-02T00:40:45Z..2026-12-02T01:50:36Z/2128,\
1794770213=2026-11-17T01:19:37Z..2026-11-17T02:23:32Z/1963,\
1792959192=started_at..2026-10-25T22:38:39Z/4475\
+2026-10-26T00:27:19Z..2026-10-26T01:55:17Z/2676\
+2026-10-26T01:55:19Z..2026-10-26T02:37:39Z/1288\
+2026-10-26T02:37:40Z..2026-10-26T03:28:58Z/1560"

# Always dry-run first (the default) and compare every row with the table below.
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --restart-dropped "$RESTART"
# Then write — wh and intervals of the rows whose verdict is "write".
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --apply --restart-dropped "$RESTART"
```

Each target is `ID=START..END/WH`, and one id may name several blocks joined
with `+`. The instants are ISO-8601 with an explicit offset (`Z`); the
energy is positive and finite. A comma may separate targets and the flag may
repeat, so the four-record invocation is one paste. A malformed target, an
instant without an offset, a non-number, a non-positive energy, or a start
not strictly before its end is a usage error (exit 2, before anything is
read); the same session named twice is one too. The mode is **mutually
exclusive with every other named mode**: one invocation repairs one kind
of defect.

- The record must still be the evidenced shape: `wh` a finite number ≥ 0,
  a non-empty list of usable, non-overlapping intervals in start order, and
  `wh` equal to that list's sum — at the journal's six-significant-digit
  precision, which is how the two records whose `wh` carries float noise
  (`25357.210000001603` against a list summing `25357.21`) reconcile; a
  difference that is only the two additions' rounding (the bridge accumulates
  `wh` tick by tick, this tool sums the list) is that same noise.
- Every named block must end inside the record's stored span and may not
  overlap a stored interval. Its open may precede the record's `started_at`:
  that field is the charger's charging-timer start, derived at close as
  `ended_at − elapsed`, so `1796411787`'s block opened at 19:16:22Z and the
  record starts at 19:16:27.135019Z.
- A restart drops whichever block was open, so a record that kept charging
  after it reopens writes later intervals too: `1794770213`'s block belongs
  between its 16 Nov and 17 Nov sessions, and `1792959192`'s last three
  between its 25 Oct and 26 Oct ones. The write inserts every block at its
  start-order position — it is **additive**, never a rewrite of a stored
  interval — and sets `wh` to the merged list's exact sum. This is one of the
  two modes that write `intervals` (the other is `--outage-unticked`, below);
  `started_at`, `ended_at`, `elapsed`,
  `counter_close_wh` and every other field stay exactly as they were.
- A block the stored list already carries is left in place rather than
  inserted again, so a record repaired in two runs (or one that gained a
  newly found block after a repair) can take the rest without hand-pruning
  the target; the row's block count then reads `N of M`, N the named blocks
  the record does not already store (the same count on a refused row, where
  no write happens).

**Evidence-tied and idempotent.** The verdicts, in precedence order: `missing`
(no such document); `open` (`open: true`, before any shape or eligibility check);
`already-corrected` (the stored list already carries every
named block and `wh` equals its sum — the rerun state); `changed` (the record
no longer reconciles, or its list is unusable or unordered); `blocks-unordered`
(the named blocks are not in start order or overlap each other);
`block-outside-span` (a block's end falls outside the stored span);
`block-overlaps` (a block overlaps a stored interval); and only then `write`.
Nothing outside `write` is ever written, so a second run proposes nothing.

The dry run prints, per named record: the stored `wh` (raw, as Firestore
returned it), the stored interval sum, the block count, the proposed merged
sum and the verdict — then every named block with its start, end and energy.
For the four records:

```
session              verdict               stored wh     int. sum blocks  proposed wh
-------------------------------------------------------------------------------------
1796411787           write              25357.210000001603     25357.21      1     35818.21
1796172049           write              17208.177999999985     17208.18      1     19336.18
1794770213           write              48037.966995     48037.97      1     50000.97
1792959192           write              46436.672999999995     46436.67      4     56435.67

named blocks:
session              start                 end                           wh
---------------------------------------------------------------------------
1796411787           2026-12-04T19:16:22Z  2026-12-05T00:52:51Z    10461.00
1796172049           2026-12-02T00:40:45Z  2026-12-02T01:50:36Z     2128.00
1794770213           2026-11-17T01:19:37Z  2026-11-17T02:23:32Z     1963.00
1792959192           started_at            2026-10-25T22:38:39Z     4475.00
1792959192           2026-10-26T00:27:19Z  2026-10-26T01:55:17Z     2676.00
1792959192           2026-10-26T01:55:19Z  2026-10-26T02:37:39Z     1288.00
1792959192           2026-10-26T02:37:40Z  2026-10-26T03:28:58Z     1560.00

summary: 4 to write, 0 skipped (0 open, 0 already-corrected, 0 changed, 0 missing, 0 block-outside-span, 0 block-overlaps, 0 blocks-unordered)
```

`--before` does not apply to these records: they closed long after that bound.

**Procedure** (on the Pi, as the owner):

1. Dry run the four-record invocation above and compare every row with the
   table. If any row does not read `write`, stop and check its verdict before
   proceeding.
2. Run the same invocation with `--apply`. Each named record's `intervals`
   gains its block(s) at their start-order positions and `wh` becomes the
   merged sum; every other field stays exactly as it was. The update is
   conditioned on the document version the run classified, so a bridge close
   or merge in between makes it fail rather than overwrite newer evidence. A
   rejected or precondition-failed write prints `FAILED sessions/<id>` and
   exits 1; re-run the dry run to re-classify before retrying.
3. Re-run the dry run: every row must read `already-corrected` and the summary
   `0 to write`. That is the idempotency check.
4. Check History: these records already priced per interval — their lists
   reconcile — but without the dropped blocks; each affected day now
   attributes those restored blocks too, so its residual (recorded kWh −
   session-attributed kWh) falls from the dropped energy to the normal
   one-poll shortfall:

| Day    | Recorded kWh | Attributed before | Residual before | Residual after |
| ------ | ------------ | ----------------- | --------------- | -------------- |
| 25 Oct | 35.849       | 25.818            | +10.031         | +0.032         |
| 16 Nov | 15.755       | 13.794            | +1.962          | −0.002         |
| 1 Dec  | 17.862       | 15.710            | +2.152          | +0.024         |
| 4 Dec  | 27.028       | 16.558            | +10.470         | +0.009         |

**A stale counter restore's over-count (#266 § 1) — `--stale-restore`.** The
inverse of the legacy under-count: the stored `wh` sits **above** an
energy-complete interval list, past the historical repair band, and the energy above the list
is not energy at all. On 21 Nov 2026 the watchdog restarted the charger gateway
and the charger restored _all_ its energy counters from a checkpoint about
9.5 hours old. `sessions/1795281665` closed at **14890.8 Wh** — 9557 Wh of
which the counter had already carried into the previous record — and
`--carried` then subtracted that record's 2629.64 Wh, leaving **12261.16**
against intervals summing **5335.279** (1.729 + 5333.55). The carried repair's
premise, that a bridge restart and a charger outage left about 6.9 kWh
unticked, was unsound: the 6.9 kWh is the stale checkpoint's figure, and the
two intervals are the energy that was actually delivered.

The historical journal (UTC, the bridge's own timestamps) shows the restore
after a restart over the now-removed MQTT path:

```
11-21T19:31:50Z  watchdog: restart_gateway -> mqtt restart device=gateway
                 (failures=3 http_ok=False controller_ok=True charging=False mqtt_ready=True)
11-21T19:32:25Z  total_energy reset; rebaselining history
11-21T19:32:40Z  day counter rollover observed at 2026-11-21 12:32:40 local
                 (14.956 -> 5.512 kwh); rebaselining
11-21T19:32:40Z  month counter rollover observed at 2026-11-21 12:32:40 local
                 (218.031 -> 208.588 kwh); rebaselining
11-21T20:12:37Z  interval opened: baseline 9557 Wh
11-21T23:06:15Z  session recorded: 1795281665 (14890.8 Wh)
```

Every restored value points at about 02:59 that night, inside the overnight
block already stored in `sessions/1795224371` (`session_energy` 9557 Wh); the
lifetime counter seeds moved 603.3132 → 606.5267 against 12.657 kWh bridged —
9.44 kWh lost, the same figure as the day and month drops. After the restore
the charger's own day counter moved 5.512 → 10.847 kWh, exactly the +5.335 kWh
of the 20:12–23:06Z block: nothing more was delivered. The charger is 120 V ×
16 A (≈1.85 kW), so 6.9 kWh needs at least 3.7 h; the window was 84 minutes,
the car was unplugged, and the day document's hours 11–12 hold 0.002 kWh. The
interval sum is bounded by three independent readings: the journal's own
figures ((2631.89 − 2630) + (14890.8 − 9557) = 5335.69 ± 1.5 Wh), the day
document (hours 13–16: 5.3346 kWh) and the charger's day counter (+5.335 kWh).

```bash
# Always dry-run first (the default) and compare the row with the table below.
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --stale-restore 1795281665=12261.16
# Then write — only the wh field of the rows whose verdict is "write".
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --apply --stale-restore 1795281665=12261.16
```

Each target is `ID=ORIGINAL`; the grammar is the carried mode's with one
figure (whitespace tolerated, an id with whitespace or `/` rejected, comma
lists and repeated flags, a malformed or non-positive figure a usage error,
exit 2 before anything is read). The mode is **mutually exclusive with every
other named mode**: one invocation repairs one kind of defect.

- **ORIGINAL** is the record's stored `wh` — the figure the operator reads
  before the repair, which for this record is the 12261.16 `--carried` wrote
  (the journal's own last `session recorded` line holds the pre-carried
  14890.8). It is the anchor that makes the mode evidence-tied and idempotent:
  for records not marked `open: true`, the write still requires a match at the
  journal's own `%g` precision.
- The document must be the inverse of the legacy shape: a non-empty, usable,
  non-overlapping list in start order whose sum sits **strictly below** the
  stored `wh` by more than the historical repair band,
  `max(250 Wh, 2% of stored Wh)`. A list inside the
  band, above the stored figure, empty, unusable or unordered is
  `not-stale-restore`: that is not this over-count and no write here could
  repair it.
- The written `wh` is the **exact interval sum** — 5335.279 here. `intervals`
  is not written: the list is already the correct evidence.

**The shape is necessary, not sufficient.** `wh` above an energy-complete
interval list is **not unique** to this over-count: a short list is also the
legitimate #229/#254 shape, where the aggregate carries energy no interval
does. A read-only census of production `sessions` at this head found **four**
records that satisfy the shape — the target and three the mode must **never**
be pointed at:

| never name   | stored `wh` (ORIGINAL) | interval sum | why its `wh` is the better figure                                                                                                                  |
| ------------ | ---------------------- | ------------ | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `1795224371` | 21580.57               | 17196.984    | the #254 epoch-partial repair: its list is short by the boot-truncated earlier epoch, and `--epoch-partial` already reports it `already-corrected` |
| `1794598243` | 13977.85               | 9446.787     | the short-list class (#229): energy drawn before the restart or the first observation lives in `wh` only                                           |
| `1792613313` | 10833.34               | 3134.83      | the same class: no interval holds the energy `wh` carries                                                                                          |

Naming any of the three would discard 4.4–7.7 kWh of valid energy — and the
rerun would then read `already-corrected`, so the tool could not tell its own
damage from a correct repair: the mistake self-hides. The sufficiency test is
therefore the **journal**, not the verdict. Before `--apply`, confirm this
record's own stale-restore evidence inside its span: a
`watchdog: restart_gateway` followed by `total_energy reset; rebaselining
history` (and the day/month rebaseline lines), or a stale
`interval opened: baseline <N> Wh` after that restart. The 21 Nov sequence
above is that evidence for `1795281665`.

**Evidence-tied and idempotent.** The verdicts, in precedence order: `missing`
(no such document); `open` (`open: true`, before any eligibility check);
`already-corrected` (the stored `wh` already equals the interval sum at
journal precision — the rerun state); `not-stale-restore` (the shape does not
hold); `changed` (the stored `wh` no longer equals ORIGINAL); and only then
`write`. The idempotency check precedes the shape test because the corrected
figure _is_ the interval sum, which the shape test would otherwise refuse as
not below itself. Nothing outside `write` is ever written, so a second run
proposes nothing.

The dry run prints, per named record, the stored `wh` (raw), the interval sum,
the evidenced original, the proposed `wh` and the verdict — at four decimal
places, the precision the #266 evidence carries:

```
session              verdict               stored wh     int. sum     original  proposed wh
-------------------------------------------------------------------------------------------
1795281665           write                  12261.16    5335.2790   12261.1600    5335.2790

summary: 1 to write, 0 skipped (0 already-corrected, 0 changed, 0 missing, 0 not-stale-restore, 0 open)
```

| record id    | stored `wh` (ORIGINAL) | interval sum = written `wh` | intervals          |
| ------------ | ---------------------- | --------------------------- | ------------------ |
| `1795281665` | 12261.16               | 5335.279                    | 1.729 + 5333.55 Wh |

`--before` does not apply to this record: it closed long after that bound (the
legacy mode files it `intervals-short`). The read-only scan below does not
select it either: its predicates look for lists that **exceed** `wh`, and this
defect is the inverse (a list below `wh`), so this mode names its own evidence.

**Procedure** (on the Pi, as the owner):

1. Confirm the record is the stale-restore one: its id is `1795281665`, and
   the journal shows the `restart_gateway` → `total_energy reset;
rebaselining history` sequence (or a stale `interval opened: baseline`)
   inside its span. The shape verdict is **necessary, not sufficient**: three
   other production records satisfy it — `1795224371`, `1794598243` and
   `1792613313` — and must never be named, because their stored `wh` is the
   better figure; a write there would discard 4.4–7.7 kWh of valid energy and
   the rerun's `already-corrected` would hide it.
2. Dry run the command above and compare every figure with the table. The row
   must read `write`; otherwise stop and check its verdict before proceeding.
3. Run the same command with `--apply`. Only the `wh` field changes; the
   interval list, the span, `elapsed` and `counter_close_wh` stay exactly as
   they were. The update is conditioned on the document version the run
   classified, so a bridge close or merge in between makes it fail rather than
   overwrite newer evidence. A rejected or precondition-failed write prints
   `FAILED sessions/<id>` and exits 1; re-run the dry run to re-classify
   before retrying.
4. Re-run the dry run: the row must read `already-corrected` and the summary
   `0 to write`. That is the idempotency check.
5. Check History: the record now prices per interval instead of pro-rating
   12.26 kWh, so 21 Nov's residual (recorded kWh − session-attributed kWh)
   falls from −6.370 to about +0.56 kWh. Its pair, 20 Nov, stays about −0.52:
   the two days are the pro-rata split of `1795224371`, which
   `--epoch-partial` repaired wh-only and leaves pro-rated.

| Day    | Recorded kWh | Residual today | Residual after |
| ------ | ------------ | -------------- | -------------- |
| 21 Nov | 20.296       | −6.370         | ≈ +0.56        |

**An outage's unticked energy (#266 § 2) — `--outage-unticked`.** The record
**reconciles** — its stored `wh` equals its interval sum — and is still short:
the charger gateway went unreachable while charging and charging ended during
the 31-minute outage. History booked the counter's step across the gap; the
session path measures only charging-to-charging steps and closed the block on
the recovering tick without credit. `sessions/1796698797` stores **2089.6419**
against its own intervals, 2088.6789 Wh (02:27:22–04:08:08Z) and 0.963 Wh
(13:43:54–13:45:02Z). The journalled step across the outage was **0.723 kWh**,
so the figure and the first interval are each 723 Wh short.

The journal (UTC, the bridge's own timestamps):

```
12-08T03:35:49Z  history flush on charging interval: 0.188 kWh across 1 bucket(s), 1 day doc(s)
12-08T04:07:48Z  watchdog: none (charging in progress; WATCHDOG_RESTART_WHILE_CHARGING is off)
12-08T04:08:08Z  charger online (mqtt)
12-08T04:08:08Z  history flush on hour rollover: 0.723 kWh across 1 bucket(s), 1 day doc(s)
12-08T04:08:08Z  session recorded: 1796698797 (2088.68 Wh)
12-08T13:45:02Z  session recorded: 1796698797 (2089.64 Wh)
```

The history side accepted the `total_energy` step across the gap (0.723 kWh,
booked in hour 21); the session side closed the block on the recovering tick
without it. The day document's verdict is exact: `history/2026-12-07`
`gap_wh` **724.545** — the 723.0 Wh of outage energy plus about 1.5 Wh of the
ordinary close-tick loss. The charger's own day meter (10.015 kWh) includes
it, so it is real energy, delivered inside the stored interval's own span — a
`wh`-only repair would leave the list 723 Wh short and the web would pro-rate
across the plug-in.

```bash
# Always dry-run first (the default) and compare the row with the table below.
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --outage-unticked 1796698797=2089.64/2088.68/723.0
# Then write — wh and intervals of the rows whose verdict is "write".
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  pi/.venv/bin/python pi/repair_session_wh.py --apply --outage-unticked 1796698797=2089.64/2088.68/723.0
```

Each target is `ID=ORIGINAL/INTERVAL/ADD`; the grammar is the epoch modes' with
three figures (whitespace tolerated, an id with whitespace or `/` rejected,
comma lists and repeated flags, a malformed or non-positive figure a usage
error, exit 2 before anything is read). The mode is **mutually exclusive with
every other named mode**.

- **ORIGINAL** is the `wh` the journal's **last** `session recorded: <id>`
  line carries — 2089.64, the closed record's figure. **INTERVAL** is the
  energy the affected interval stores (2088.68, the journal's first line);
  **ADD** is the step across the outage (723.0). All three are compared at the
  journal's own precision (`%g`, six significant digits).
- The document must still reconcile: a non-empty, usable, non-overlapping
  interval list in start order whose sum equals the stored `wh` at journal
  precision (binary noise included — the bridge accumulates `wh`, this tool
  sums the list). Exactly one stored interval must carry INTERVAL. No match is
  `not-outage-unticked`; more than one is `ambiguous-interval` (real only for
  sub-granularity intervals).
- The write adds ADD to that interval's energy **and** to the stored `wh`, in
  one conditioned update, so the list and the aggregate stay reconciled. The
  span, `elapsed`, `counter_close_wh` and every other interval entry stay
  exactly as they were. This is the second mode that writes `intervals`.

ADD and INTERVAL are operator-supplied, so they are evidence the tool cannot
derive: confirm ADD from the journal's `history flush on hour rollover: 0.723
kWh` line across the outage, or from the day document's own `gap_wh` (724.545
for 7 Dec — the step plus about 1.5 Wh of ordinary close-tick loss). The row
proves the reconciles-and-carries-INTERVAL shape; it cannot prove the step's
size.

**Evidence-tied and idempotent.** The verdicts, in precedence order: `missing`
(no such document); `open` (`open: true`, before any eligibility check);
`already-corrected` (the write's own artefacts — the list
reconciles with the stored `wh` and exactly one interval carries
INTERVAL + ADD — the rerun state, recognised for every named ADD rather than
by the aggregate's `%g` against ORIGINAL + ADD); `not-outage-unticked` (the
list does not reconcile, is unusable or unordered, or no interval carries
INTERVAL); `ambiguous-interval` (more than one does); `changed` (the stored
`wh` no longer equals ORIGINAL); and only then `write`. The idempotency check
precedes the shape test so the corrected figure — which no longer carries the
evidenced interval energy — is never mistaken for a shape refusal. Nothing
outside `write` is ever written, so a second run proposes nothing.

The dry run prints, per named record, the stored `wh` (raw), the interval
sum, ADD, the proposed `wh` and the verdict — then the matched interval's
stored span, its current energy and the energy the write gives it:

```
session              verdict               stored wh     int. sum          add  proposed wh
-------------------------------------------------------------------------------------------
1796698797           write              2089.6419000000005    2089.6419     723.0000    2812.6419

matched interval:
session              start                 end                             wh       new wh
------------------------------------------------------------------------------------------
1796698797           2026-12-08T02:27:22Z  2026-12-08T04:08:08Z     2088.6789    2811.6789

summary: 1 to write, 0 skipped (0 already-corrected, 0 changed, 0 missing, 0 not-outage-unticked, 0 ambiguous-interval, 0 open)
```

| record id    | stored `wh` (ORIGINAL) | interval (INTERVAL) | ADD   | written `wh` | written interval |
| ------------ | ---------------------- | ------------------- | ----- | ------------ | ---------------- |
| `1796698797` | 2089.64                | 2088.68 Wh          | 723.0 | 2812.6419    | 2811.6789 Wh     |

`--before` does not apply to this record: it closed long after that bound (the
legacy mode files it `reconcile`).

**Procedure** (on the Pi, as the owner):

1. Confirm ADD from the journal (`history flush on hour rollover: 0.723 kWh`
   across the outage) or the day document's `gap_wh` (724.545), and INTERVAL
   from the stored record. Both are operator-supplied: the dry run proves the
   shape and names the matched interval, never the step's size.
2. Dry run the command above and compare every figure with the table. The row
   must read `write`, the matched interval `2026-12-08T02:27:22Z…04:08:08Z`
   with 2811.6789 Wh. If the verdict or interval differs, stop and investigate
   before proceeding.
3. Run the same command with `--apply`. `wh` and the matched interval's energy
   change; the span, `elapsed`, `counter_close_wh` and the other interval
   stay exactly as they were. The update is conditioned on the document
   version the run classified, so a bridge close or merge in between makes it
   fail rather than overwrite newer evidence. A rejected or precondition-failed
   write prints `FAILED sessions/<id>` and exits 1; re-run the dry run to
   re-classify before retrying.
4. Re-run the dry run: the row must read `already-corrected` and the summary
   `0 to write`. That is the idempotency check.
5. Check History: 7 Dec now prices the outage energy inside its own interval,
   so the day's residual falls from +0.725 to about +0.002 kWh.

| Day   | Recorded kWh | Residual today | Residual after |
| ----- | ------------ | -------------- | -------------- |
| 7 Dec | 10.052       | +0.725         | ≈ +0.002       |

**Completing the October archive from day meters.**

Dry-run the closed local window in the same timezone as the history meters:

```bash
pi/.venv/bin/python pi/repair_day_split.py 2026-10-19..2026-10-22
```

The timezone defaults to `$TZ` or `/etc/localtime`; use `--tz America/Denver`
if running off the Pi. Each day must have a usable `kwh` and be past the
verdict deferral window. A contributing `open: true`, missing endpoint, or
session crossing the window's bounds refuses the window. A whole-window
shortage at or below the 250 Wh observation floor is `not-short`, even with
a sizable pro-rata daily residual: 19–22 Nov is only 38.107 Wh short overall.

The split pins observed intervals that reconcile with stored `wh` within
`max(250 Wh, 2% of wh)` as fixed evidence. Lists marked `day-split` are derived
again and reported as `settled` if the list is unchanged. A positive meter on
a day with no contributing session is `unreachable` and does not block splits
on other days. If all midnight splits are observed and the shortage is only
on orphan days, or reconciliation would disregard fixed evidence, the
window reports `fixed-intervals-conflict` and writes nothing.

For remaining sessions the tool pins single-day totals and continuous
wall-clock shares, then assigns daily remainders to sole unpinned sessions
oldest day first. If a day is still contested, it pins the earliest session's
stored balance only if that session has just one share left, then retries
daily remainders. A proposed total below stored `wh` is refused. If demand
exceeds stored `wh`, the tool preserves the latest shares and leaves the
excess unassigned on the earliest day(s). The day table shows the unassigned
Wh; the session table shows each proposed share's density and exact endpoints.

**Why S3 is not extended.** `1792613313` stores 10,833.34 Wh over 21,121 s,
or 1846.5 W, in the observed 1841–1847 W band. Even at the 1920 W pilot
ceiling it could deliver only 11,264.5 Wh in that time. Assigning the
21 Oct shortfall to S3 would imply 2076.7 W or about 44–45 additional
charging minutes at observed power. The meters show a conflict but do not
establish additional charging in S3, so the repair does not extend it.

Expect three midnight-bounded splits, with all session Wh unchanged:
`1792455533` gets 10501.426627 / 959.637983 Wh, `1792543109` gets
6288.073457 / 553.343543 Wh, and `1792613313` gets 10785.585000 / 47.755000 Wh.
20 and 22 Oct match the meters; 21 Oct attributes 11,338.929 Wh and leaves
1,350.311 Wh for residual pricing (#279). The unreachable 19 Oct residual
remains about 1.267 kWh. Calculations use raw meter and timestamp precision.

Only after checking the dry run, repeat with `--apply`. Each update is
conditioned on the session version classified. It writes only `intervals`
and `intervals_source: "day-split"`; it never changes session energy or
elapsed time, history, or its write-once `gap_wh` verdicts. A failed update
stops the run; re-read with a new dry run before retrying the remaining
splits. Once all splits are applied, a rerun reports `settled` and `0 to write`.

**Is it the only one?** The read-only scan PR #246 wrote for this unit answers
issue #242's open question, and it stays owner-run: the local attempt found no
service-account key and exited 1 having read nothing. It streams `sessions`
once, writes nothing, and tags each candidate with the shape that selected it.
`epoch_candidate` is the epoch-only shape — the stored `wh` equals the last
interval at the journal's own `%g` precision (the comparison the classifier
uses, not an absolute epsilon), an earlier interval exists, and the sum exceeds
`wh` by more than `max(250 Wh, 2%·wh)`. `suffix_candidate` is the split
post-clear shape — at least three intervals with finite non-negative figures,
the stored `wh` equal to some **trailing run's** sum at `%g`, and the whole list
past that same band. `partial_candidate` is the boot-truncated earlier-epoch
shape — at least two intervals with finite non-negative figures and a stored
`wh` equal to the **last** interval at `%g`, with no band test: the unmeasured
energy is in no interval, so the list's excess over `wh` is only the measured
remainder, which can sit inside the band. None reads a journal figure. Every
other document with at least two intervals whose list exceeds `wh` past the
band and which no predicate selected is printed as an **unexplained row**; that
count must be zero after the #253–#255 repairs, and any row needs its own
journal evidence, its own mode and its own issue — never a figure derived from
the document.

A candidate whose `--epoch-only` dry run refuses because the earlier intervals
sum **below** the journal's PRIOR is the #254 shape: dry-run it with
`--epoch-partial` and the record's ORIGINAL/PRIOR from the journal. A row
selected **only** by `partial_candidate` — the stored `wh` equals the last
interval and the earlier intervals sit inside the stored figure's band — is
checked in the journal for an earlier `session recorded: <id>` line: none means
nothing is owed, while one gives ORIGINAL (the last line) and PRIOR (that line)
for a `--epoch-partial` dry run. The live record is an `epoch_candidate` hit as
well, because its 828.364 Wh remainder is past the band; the predicate covers
the records that test cannot see.

A `not-epoch-partial` refusal because the earlier intervals already sum to
PRIOR is the epoch-only shape inside the web band: the partial shape needs that
sum strictly below PRIOR, so an equal sum fails its shape test, while the stored
`wh` sits below the interval sum by an amount the band covers, so
`--epoch-only` refuses it too (`not-epoch-only`) at its band gate. Both modes
refuse it by design and nothing is owed: the live example is
`sessions/1794428618`, 25.05 Wh short — stored `wh` 17999.42 against an interval
sum of 18024.47 — inside `max(250 Wh, 2%·stored wh)` = 359.99 Wh, and
`0 to write` in both dry runs.

The invariant that makes the net trustworthy: a `write` under any of the three
modes satisfies the matching predicate — the stored-to-ORIGINAL match every
write requires is the partial predicate's own test, and the suffix write's run
equality and band test are the suffix predicate's — so the scan cannot omit a
record `--epoch-only`, `--epoch-suffix` or `--epoch-partial` would write. Every
hit is still candidate evidence, not proof: the predicates skip the
classifier's usability and ordering checks, so a hit can be refused there. Each
hit needs its own ORIGINAL/PRIOR from the journal and a dry run before anything
is written. Run it on the Pi before the applies:

```bash
cd ~/ChelEVSE && pi/.venv/bin/python - <<'PY'
import os, sys
sys.path.insert(0, "pi")
import repair_session_wh as repair
from session_wh_repair import energy_tolerance, epoch_candidate, partial_candidate, suffix_candidate

key = repair.resolve_service_account_key(dict(os.environ))
if not key.is_file():
    raise SystemExit(f"no service-account key at {key}")
db = repair.make_client(key)


def figures(doc):
    """The interval energies, or None when the list is not all numbers."""
    intervals = doc.get("intervals")
    if not isinstance(intervals, (list, tuple)):
        return None
    values = [e.get("wh") if isinstance(e, dict) else None for e in intervals]
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return None
    return [float(v) for v in values]


counts = {"epoch-only": 0, "epoch-suffix": 0, "epoch-partial": 0, "unexplained": 0}
for snap in db.collection("sessions").stream():
    doc = snap.to_dict() or {}
    values = figures(doc) or []
    wh = doc.get("wh")
    if epoch_candidate(doc):
        shape = "epoch-only"
    elif suffix_candidate(doc):
        shape = "epoch-suffix"
    elif partial_candidate(doc):
        shape = "epoch-partial"
    elif (
        len(values) >= 2
        and isinstance(wh, (int, float))
        and not isinstance(wh, bool)
        and sum(values) - wh > energy_tolerance(wh)
    ):
        shape = "unexplained"
    else:
        continue
    counts[shape] += 1
    print(f"{snap.id}: {shape} wh={wh:g} sum={sum(values):g} "
          f"ended_at={doc.get('ended_at')}")
print(f"{counts['epoch-only']} epoch-only, {counts['epoch-suffix']} epoch-suffix, "
      f"{counts['epoch-partial']} epoch-partial, "
      f"{counts['unexplained']} unexplained; nothing written")
PY
```

The credential rules are the same for all eight modes. The tool refuses `--apply`
without a service-account key, printing the expected
paths (`GOOGLE_APPLICATION_CREDENTIALS`, `FIREBASE_SERVICE_ACCOUNT` from
`private/bridge.env`, or `private/service-account.json`). It also refuses
to run at all — dry-run included, exit 1 — when
`GOOGLE_APPLICATION_CREDENTIALS` and the bridge's
`FIREBASE_SERVICE_ACCOUNT` both resolve to keys whose `project_id`s differ:
both key paths and both projects are printed with the remedy (unset
`GOOGLE_APPLICATION_CREDENTIALS` or point it at the bridge key). A stale
deploy variable — the exact workflow
[../docs/DEPLOY.md](../docs/DEPLOY.md) documents — would otherwise silently
win the precedence and retarget the tool to another project's `sessions`;
this is the deploy guard's own cross-check
(`scripts/check-firebase-project.mjs`).

### Maintenance: verifying the month documentId range

`pi/smoke_month_range.py` is the read-only live check of the documentId
range query `_month_totals` runs every tick (#161, #208): per month it
compares the range's documents against an independent client-side scan of
`history`, spot-checks both bounds on the month's first-day document, and
asserts `bridge._month_totals` itself returns the control's sum. Its only
Firestore calls are `stream()` reads — the source contains no write call at
all — and it refuses to run when `GOOGLE_APPLICATION_CREDENTIALS` and the
bridge's `FIREBASE_SERVICE_ACCOUNT` name different projects (the deploy
guard's cross-check again). The owner runs it on the Pi, plain — no
worktree dance needed:

```bash
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json pi/.venv/bin/python pi/smoke_month_range.py
# Specific months (repeatable; default is the current and previous month):
pi/.venv/bin/python pi/smoke_month_range.py --month 2026-10 --month 2026-11
```

Finding (2026-11-21, project `chelevse`): the string-bound form merged in
#207 is rejected by production Firestore (`InvalidArgument: __key__ filter
value must be a Key`); `DocumentReference` bounds are the documented
requirement (googleapis/python-firestore#153) and returned exactly the
month's documents — the form `_month_totals` has used since. Exit 0 is the
green verdict; the `SMOKE PASS/FAIL` summary line is the evidence to quote.

### Push notifications (FCM)

A single background daemon worker performs every send via the Admin SDK. Three
sources queue a push, and only three (#158, D9):

| Event                                                                                                       | Body                                                                                                                        |
| ----------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| A newly observed advisory the firmware rated `critical`, unacknowledged, not yet alerted (one per advisory) | `Charger health: No ground recorded — see Health. Not a live fault.` / `Charger health: No ground active now — see Health.` |
| Charger stops answering (first failed poll of an outage)                                                    | `Charger offline`                                                                                                           |
| Watchdog restarts a gateway / controller                                                                    | `Charger gateway unresponsive — restart attempted` / `Charger controller unresponsive — restart attempted`                  |
| Restart attempted and the charger is still down (or allowance spent)                                        | `Recovery failed — power cycle may be required`                                                                             |
| Unhealthy but a guard blocked the restart                                                                   | `Charger unresponsive — restart blocked (…)` (names the guard; charging names `WATCHDOG_RESTART_WHILE_CHARGING`)            |
| Charger answers again after an unhealthy episode                                                            | `Charger recovered`                                                                                                         |
| Watchdog detects that the gateway rejected configured credentials (once per episode)                        | `Charger authentication rejected — check the web-admin credentials`                                                         |
| Watchdog detects unusable local credentials (once per episode)                                              | `Charger credentials are unusable — check CHARGER_USER and CHARGER_PASS`                                                    |

The title is always `ChelEVSE`.

**What no longer pushes.** A charge start or stop is a `status/current` write and
a `sessions/*` record, not a notification. The two `Charging started` /
`Charging stopped` bodies are gone; the health alert below replaced them.

**The health alert's copy.** The body names the advisory with the same rule names
the web Health card uses (`pi/health.py` mirrors `web/js/health.js`; the two
runtimes share no module, and the table is the firmware's bounded 15-id set). The
wording follows the classification, never the severity alone: a
counter-derived advisory keeps the firmware's `critical` rating after the
condition cleared, so it reads _recorded — Not a live fault_, and only a
corroborated entry reads _active now_. Nothing in the body infers safety, and
anything the firmware rated below `critical` never pushes.

**The watermark (D3).** The dedupe key is `(id, counter_token)`, rendered as one
map key — `fault.no_ground|7` — where the token is the controller counter for
`fault.*` and the counter-backed `wear.*` rules, the settings word for
`safety.*`, the severity step for `wear.relay_life`, the `$GL` level for
`thermal.relay_thermal`, and `first_seen` for everything else. The map lives in
`status/notifications.alerted` as `{<key>: <epoch seconds>}` and is written by
the health loop's **own projection write**, in the same pass that decides the
push: the body is enqueued only after that write landed, so a repeat poll or a
failed write cannot push twice for one advisory — the watermark makes a repeat
impossible whenever both the decision and the write complete. Delivery is at most
once, and the loss side stays open: a crash between the write and the enqueue, or
a full notifier queue, can drop that one alert (it can never duplicate it). On
start-up the loop seeds the map from the stored document **before** its first
poll, so a restart whose seed read succeeds sends nothing; a failed seed read
starts from an empty watermark, so that restart re-alerts each live critical
advisory once. A key is pruned when its advisory leaves the live ring, so on a
pass that keys every entry the map stays bounded by the ring (the firmware's 15
ids). An advisory whose token has not been observed yet — no applied `/status`
counters, say — has no key to compare: that pass pushes nothing and leaves the
map whole, and the first pass with the facts decides once, on the real key. A
new trip moves the controller counter — which also voids the firmware's own ack
— so the key changes and the same advisory alerts again; an acknowledged
advisory never alerts.

`charger offline` / `charger online` are journaled only on their edges, and the
offline reason includes the HTTP status (401/403/5xx) or transport exception so
auth failures are distinguishable from an unreachable charger. Watchdog pushes
follow the same edge-only rule — see [Watchdog](#watchdog-charger-health); the
first tick after a start with no seeded state only establishes state and never
notifies, while a state seeded from `status/current` is a real baseline, so a
change that happened while the bridge was down notifies once.

On the offline edge the bridge writes `charger_online: false` **before**
queueing `Charger offline`, so the app sees the outage even if FCM is slow.
Sends never run on the status thread: a stalled FCM/network call cannot delay
status, history, or session writes. The queue is bounded (64 events); if it is
ever full the newest push is dropped with a log line rather than blocking the
loop.

Tokens are read from `fcmTokens/{id}`: the token is the document's `token` field
when it is a non-empty string, otherwise the document id itself. Every token is
sent independently inside its own try/except — one failing push never blocks the
others, and a slow push only delays later pushes, never the status loop.
`UnregisteredError` / `InvalidArgumentError` means the token is dead, so its
document is deleted and the bridge logs `pruned fcm token`; any other send error
logs one line and leaves the token in place for the next event. A failed token
read or send is only ever a log line, never a loop failure.

### Charge schedule sync

The app owns `schedule/current`:

```
schedule/current   { enabled: bool, rules: [{id, days: [0-6], start, end}] }
```

`days` uses **0 = Monday … 6 = Sunday**. `start`/`end` are `HH:MM` (24-hour);
`end < start` means the window wraps past midnight. Every `SCHEDULE_INTERVAL`
seconds the bridge normalizes the doc and mirrors it into the charger's own
scheduler, so windows keep being enforced by the charger even while the Pi is
down.

- **Validation.** A rule is used only when it has a non-empty string `id`, a
  non-empty `days` list of integers 0–6, `start`/`end` that are exactly `HH:MM`
  as 24-hour ASCII digits matched against the whole string (no trailing
  newline, no non-ASCII digits), and `start != end`. Malformed
  rules are logged and skipped; at most 20 rules are synced (2 firmware events
  each, within the firmware's 50-event limit).
- **No overlapping windows.** Per weekday (including an overnight rule's spill
  into the next day), windows must not overlap or even touch: the firmware
  resolves equal-time events by list order, so touching windows make the
  effective on/off minute ambiguous. The later rule (by `id`) in any clash is
  logged and skipped; a zero-length rule (`start == end`) is rejected.
- **Missing document never clears anything, and neither does a malformed one.**
  If `schedule/current` does not exist, the bridge logs once and leaves the
  charger's schedule untouched. If it exists but `enabled` is not a boolean,
  `rules` is not a list, or `enabled: true` has rules but none are usable, the
  bridge logs once and skips the sync — a malformed document is not an
  intentional clear. Only an explicit `enabled: false` (or `enabled: true` with
  an empty `rules` list) clears the firmware schedule.
- **Event mapping.** Rules are sorted by `id`; rule index `i` becomes a window
  start event `2*i+1` (`state: "active"`, `time: start + ":00"`) and a window
  end event `2*i+2` (`state: "disabled"`, `time: end + ":00"`). Deterministic
  ids make the upsert idempotent and stable across polls. Our weekdays map to
  the firmware's lowercase full names (`0 → monday` … `6 → sunday`); for an
  overnight rule the end event's days shift +1 day (Sunday → Monday), so e.g.
  Sunday 22:00–06:00 ends Monday 06:00.
- **Sync.** The bridge keeps a sha256 of the normalized `{enabled, rules}` and
  only talks to the charger when it changes, on the first tick, or when the
  periodic reconcile is due (`SCHEDULE_RECONCILE_INTERVAL`, default 300 s). The
  reconcile makes a firmware reset or an edit from the charger's own UI
  self-heal even though the Firestore digest is unchanged. Each sync
  `GET`s `/schedule`, `POST`s only events whose state/time/days differ (one
  event per request — the firmware's POST body buffer is 1 KB), and finally
  `DELETE`s every existing firmware event id not in the desired set — that is
  how removed rules and disabled schedules are cleared. Every request's HTTP
  status and body are logged, followed by
  `schedule synced: N events (P posted), removed M`. The digest, the
  event-id→rule-id mapping, and the reconcile clock are recorded only after
  every request succeeded, so a failure is retried on the next tick and the
  published `active_rule_id` always uses the mapping that is actually live.
- **Window status.** Every tick reads `GET /schedule/plan` and feeds exactly
  `schedule: {in_window, active_rule_id}` into the write policy — it is
  published only when it changes (issue #95): a change arms the
  schedule-window trigger and the new value rides the status write that
  trigger causes (same write, never a follow-up), subject to the 30 s rate
  limit like any discrete trigger; an unchanged window costs zero writes.
  `in_window` is true when the firmware's `current_event` is an `active` event
  **and** the next event (its end) is due within that event's `duration`.
  `active_rule_id` is the rule that owns the event id when in a window, else
  `null`. The extra delay check matters because the plan can briefly still
  describe an event whose start lies ahead of now (right after a sync, or the
  previous week's instance); it uses only firmware-computed values, so windows
  are still never evaluated locally — the firmware enforces them. An empty
  `[]` plan (no events configured) is normal and publishes
  `{in_window: false, active_rule_id: null}` without a failure log; any other
  non-object payload is still an error.
- **No per-event current.** Schedule events are `{id, state, time, days}` and
  charge at the EVSE's configured limit. Legacy stored `amps`, `feature`, and
  `feature_value` fields remain readable but are ignored and removed by the
  next editor save.

## Commands

The app writes pending documents to `commands/{id}`; the bridge polls them every
`COMMAND_INTERVAL` seconds, applies each one to the charger, then updates the
same document to `acked` or `failed`. The query filters on `status == "pending"`
only (no composite index); the bridge sorts the results by `created_at` in
Python, oldest first, and tolerates documents without a timestamp. A pending
command older than **10 minutes** is not applied: it is marked `failed` with
`error: "stale command (older than 600s)"` without contacting the charger, so a
command queued while the Pi was offline cannot start or stop a charge hours
later.

| `type`             | Charger request                                                          | Meaning                                                                             |
| ------------------ | ------------------------------------------------------------------------ | ----------------------------------------------------------------------------------- |
| `pause`            | `POST /override` `{"state":"disabled"}`                                  | Stop charging                                                                       |
| `resume`           | `DELETE /override`                                                       | Clear the manual override; the firmware scheduler/auto resumes                      |
| `set_current`      | `POST /override` `{"state":"active","charge_current":N,"max_current":N}` | Hold at `N` amps, only after `/config` verifies `N` is 6 through `max_current_soft` |
| `rapi`             | `POST /rapi` form body `rapi=<command>&json=1`                           | Advanced escape hatch for any RAPI command                                          |
| `ack_notification` | `POST /notifications/ack?id=<notification_id>`                           | Acknowledge one charger-health advisory (HTTP only — see below)                     |

`rapi.command` must be a string starting with `$` and at most 32 characters;
anything else is marked `failed` with `error: "invalid rapi"` without contacting
the charger. On a 2xx reply the document becomes `acked` and gets
`result: <ret>` (the reply's `ret` field; the raw body if it is not JSON, `null`
if absent). Non-2xx replies and request errors are marked `failed` with a short
reason containing the HTTP status/body snippet or the exception class. Unknown
`type` values fail with `unsupported type`.

### Acknowledging a health advisory

`ack_notification` carries one `notification_id` — a firmware rule name such as
`fault.no_ground` — validated against `^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$` with a
64-character cap. Anything else fails with `error: "invalid notification id"`
before any request is sent (and with no `transport`, since nothing was). The
same grammar and cap are enforced by `firestore.rules`, so a doc the bridge
would refuse cannot be created.

It is **HTTP-only, deliberately** (D4): the gateway publishes no per-advisory
MQTT surface — only the `{count, severity}` rollup on `<base>/notifications` —
so there is nothing to publish. `apply_command` routes it to the HTTP path
before the MQTT-ready check, even when the broker is connected and subscribed,
and there is no MQTT arm to fall back from.

Success is **2xx only**; the firmware's answers are mapped to plain reasons:

| Charger reply | Command outcome                                                       |
| ------------- | --------------------------------------------------------------------- |
| `2xx`         | `acked` (`transport: "http"`) and the Firestore acknowledgement below |
| `404`         | `failed`, `error: "no such active notification"` (not currently live) |
| `400`         | `failed`, `error: "id required"`                                      |
| `403`/`405`   | `failed`, `error: "acknowledgement refused by the charger (HTTP …)"`  |
| other non-2xx | `failed` with `HTTP <status>: <body snippet>`                         |

On a 2xx the bridge merges `acks: {<notification_id>: <epoch seconds>}` into
`status/notifications` with `set(..., merge=True)` — a **nested map merge**, and
the only field family the command writes there. The health loop's own merges
project their content fields (`reachable`, `source`, `gates`, `counters`,
`advisories`, `alerted`, `ack_command`) and never `acks`, so a poll can neither
clobber an acknowledgement nor be clobbered by one, and no read-modify-write of
the `advisories` list is needed. `ack_command` is a bridge-build capability
fact, not an observation: `true` on every projection this bridge writes, absent
on documents written by an older bridge that cannot acknowledge over HTTP, so
the web's ack control will gate on `=== true` (fail closed; that gate lands
with PR-4). The map is bounded by the firmware's 15 advisory ids, so it is
never pruned. The write is counted as `health` (no new kind).

**Ordering: charger → Firestore → command doc.** The acknowledgement is written
_before_ the command document is settled, so a charger 2xx that cannot reach
Firestore still settles `acked` (the charger really did acknowledge it) and the
next 300 s health poll repairs the visible state from the gateway's own `acked`
flag. A failed or 404 ack writes nothing at all, so the previous state stays
intact. The settled-command retry memory is unchanged: it retries the command
document's status write, never the acknowledgement.

Applying a command and writing its `acked` status are separate steps. If the
ack write fails, the bridge remembers that command id in memory and retries the
write on later polls without calling the charger again. That memory is
process-local, so if the bridge restarts between the two steps the command is
re-applied: delivery is **at-least-once across restarts**. `pause`, `resume` and
`set_current` are idempotent; non-idempotent `rapi` commands remain gated
client-side.

### Commands over MQTT (issue #46)

With `MQTT_ENABLED=true` **and** the source ready — broker `connected` and
`<MQTT_TOPIC>/#` `subscribed` — the command loop publishes to the charger's
native topics instead of calling the HTTP API. Readiness is checked once,
immediately before the publish. HTTP stays the fallback when MQTT is not ready
_at that moment_; the flag alone does not switch the command path if the
subscription was denied or the link is down.

| `type`        | Publish on `<base>/…`                                                                                                                   | Acknowledged by                                                                                                                                             |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pause`       | `override/set` `{"state":"disabled"}`                                                                                                   | retained `override` `{"state":"disabled",…}`, or a status view with `manual_override: 1` and `state: 254/255`                                               |
| `resume`      | `override/set` `clear`                                                                                                                  | retained `override` `{"state":"null"}` (the firmware's auto state) or `manual_override: 0`                                                                  |
| `set_current` | `override/set` `{"state":"active","charge_current":N,"max_current":N}`                                                                  | retained `override` with `state: "active"` and `charge_current: N` (or `manual_override: 1` with `pilot: N`; clamped holds confirm at `pilot: max_current`) |
| `rapi`        | `rapi/in/<command>` with the parameters as the payload (`$FS 20` → topic `rapi/in/$FS`, payload `20`; empty payload without parameters) | the next `rapi/out` reply: `$OK…` → `acked` with the reply in `result`; `$NK…` → `failed` with the reply in `error`                                         |

Override commands wait `COMMAND_CONFIRM_SEC` (5 s) for the retained
`<base>/override` document, which the firmware rewrites on every change — it
distinguishes `"null"` (auto), `"disabled"` (pause) and `"active"` (hold),
whereas the status `manual_override` field is `1` for either override. The raw
status seed is the fallback for the moment before that document lands. Because
`manual_override` alone cannot separate pause from hold, a pause is confirmed
from a status view only by `manual_override: 1` **plus** a non-charging EVSE
state (`254` sleeping or `255` disabled; 8.2.3 pauses into `254` and `255` is
never observed). A sleeping charger with no override reports the same `254`
with `manual_override: 0`, so the override flag is what separates the two. A
hold is confirmed from `pilot`, which tracks the held setpoint up to the EVSE's
configured maximum. The clamp (`pilot` == the `/status` `max_current`) is
defensive-only: a hold above the `/config` soft maximum is now rejected before
any send, so only a `/status.max_current` below that soft limit (firmware
derating) can reach it. A retained document that is
`"active"` but names no current confirms nothing — it cannot distinguish an
applied hold from a lost publish — and falls through to the `/status`
reconcile. A timeout does **not** re-apply the command: the
bridge reads `/status` once (read-only) and accepts it if the status already
reflects the target state, otherwise marks it `failed` with
`no confirmation within 5s (…)`.

That same `254` pair sets the published label: `parse_status` derives
`state_label: "stopped"` for `254` with `manual_override: 1` and `"sleeping"`
for the same `254` otherwise, so a user Stop reads **Stopped** on the Status
screen instead of **Sleeping**. `manual_override` stays a raw `/status` field —
it is not added to `status/current`; the label is the only derived value.

RAPI replies carry no correlation id, so RAPI publishes are serialised: one
lock covers the publish and the wait, making the next `rapi/out` belong to the
command in flight. The topic is the command itself (`$FS`), the parameters go in
the payload, and the wait starts from the reply count captured _before_ the
publish; the _first_ reply after that count is the command's answer (a second
reply in the same window cannot displace it). A reply that is not `$OK…` fails
the command with the reply in `error`; a missing reply fails with
`no rapi/out within 5s` and keeps the lock for `RAPI_QUARANTINE_SEC` (2 s), so a
reply arriving late for the abandoned command is retired instead of settling the
next one. A reply arriving after that quarantine still cannot be distinguished —
the firmware sends no correlation id.

**Fallback and double-apply.** HTTP runs only when MQTT was not usable _before_
a publish (disabled, disconnected, or subscription denied), with identical
validation, acknowledgement and lifecycle semantics. A publish the client
refuses (no connection, `rc ≠ 0`) also falls back, because nothing was
delivered. A publish the client accepted never falls back: if the broker drops
before the acknowledgement, the command is reconciled from the retained
override/`rapi/out`/status or marked `failed`, never re-applied. The settled
memory also covers failed commands whose status write did not land, so a
published command is not repeated on the next poll. Every command document
records the transport that **carried** the request — `transport: "mqtt"` or
`"http"` — on success and on any failure after a send (a refused MQTT publish
that falls back and then fails over HTTP records `"http"`); a command rejected
before anything was sent (validation, unsupported type, stale, a failed
`/config` read) records no transport. The journal logs
`command transport: <transport> (…)` when the path changes. Validation (verified `/config` soft/hard limits, RAPI `$` and ≤32 characters) and the 10-minute
staleness rule are unchanged, and `status` lifecycle is unchanged; the error
copy gains one pre-send case, a failed `/config` read settling as
`charger config read failed (<exception>)` with no transport.

## Tests

The bridge and ACL helper have stdlib `unittest` coverage under `pi/tests/`
with in-memory Firestore/HTTP/MQTT fakes; no charger, broker, Firestore, or FCM
access is needed. `pi/tests/test_mqtt.py` covers the topic mapping, the
debounce/merge, the raw-snapshot → `parse_status` → document path (units,
derived fields, no uncurated keys), the no-nulling rule, the pre-seed partial
snapshot (no transition, no session), fallback, the config-version trigger with
its failure retry, source transitions, the stale-reconcile ordering guard, the
CONNACK/SUBACK failure logs and the no-duplicate-transition rule.
`pi/tests/test_mqtt_commands.py` covers the command path: each command type's
topic/payload, override acknowledgement (success, mismatched current, timeout,
read-only status reconcile), RAPI `$OK`/`$NK`/timeout and serialisation, HTTP
fallback when the source is not ready, a refused publish, no double-apply, and
the recorded `transport`. Run it with the same venv as the service:

```bash
pi/.venv/bin/python -m unittest discover -s pi/tests -v
```

## Logs

```bash
journalctl -u chelevse-bridge -f
```

The write counter's hourly `firestore writes: N in 24h (…)` summary, the
`write budget warning:` tripwire at 50 % of the quota, and the
`firestore write quota exceeded` line all land here (see
[Write budget and counter](#write-budget-and-counter-issue-96)).
Expect up to 12 additional `session checkpoint:` lines per hour of growing
charge (158 in the 13.27 h replay); there are none on a steady idle day.
Existing merge diagnostics may also be logged at a checkpoint.

## Uninstall

```bash
sudo systemctl disable --now chelevse-bridge
sudo rm /etc/systemd/system/chelevse-bridge.service
sudo systemctl daemon-reload
sudo rm -rf /opt/chelevse
```
