# Deploying ChelEVSE

A top-to-bottom runbook for standing up a fresh deployment: a Firebase project
(Firestore, Hosting, Auth), the Pi bridge, and the PWA. Follow it in order — each
section leaves something the next one needs.

Everything below is a placeholder you replace locally. `private/`,
`web/firebase-config.js` and `.firebaserc` are gitignored, so real values never
reach the public repo.

| Placeholder           | Meaning                                                         |
| --------------------- | --------------------------------------------------------------- |
| `<project-id>`        | Your Firebase project id (globally unique, e.g. `my-chelevse`)  |
| `<owner@example.com>` | Google account that owns the deployment (the first allowlisted) |
| `<repo-url>`          | Clone URL of this repository                                    |
| `<pi-host>`           | The Pi's LAN hostname or IP                                     |
| `<charger-host>`      | The charger's LAN hostname or IP                                |
| `<mqtt-user>`         | Broker username for the bridge and the charger                  |
| `<your-domain>`       | Optional custom domain, e.g. `charge.example.com`               |

## 1. Prerequisites

| Tool           | Version / notes                                                                                           |
| -------------- | --------------------------------------------------------------------------------------------------------- |
| Node.js        | 20 or newer (the Firebase CLI is a dev dependency and needs Node 20+)                                     |
| npm            | ships with Node                                                                                           |
| Java           | 21 LTS (the Firestore emulator needs Java 11+) — only for `npm run test:rules`                            |
| Python         | 3.13 on the Pi (the reference deployment; 3.11+ works — the bridge needs `requests` and `firebase-admin`) |
| rsync          | on the Pi; `pi/install.sh` refuses to run without it                                                      |
| git            | to clone the repo (and to run `npm run prepare`'s hooks)                                                  |
| A Raspberry Pi | Raspberry Pi OS Bookworm, wired or wireless on the charger's LAN                                          |
| mosquitto      | optional: the broker, when status is ingested over MQTT (§10.1)                                           |

From the repo root:

```bash
npm install
npx firebase --version
java -version
```

`npm install` also points git at `.githooks/` (formatting hooks) and installs
Prettier. No build step exists for the app: Hosting serves `web/` as-is.

## 2. Create the Firebase project

1. Open the [Firebase console](https://console.firebase.google.com/) and choose
   **Add project**. Pick a memorable id — it becomes `<project-id>` everywhere.
2. Google Analytics is optional; the app does not use it.

The free (Spark) plan covers a household deployment, but creating the Firestore
database may require **Blaze** (pay-as-you-go) in some projects/regions. If the
console asks you to upgrade at the next step, enable billing — the free daily
quota still applies and a single household stays far below it.

## 3. Firestore

**Build → Firestore Database → Create database.**

- Choose **Native mode** (not Datastore mode).
- Choose a location. **This is permanent** — pick the region closest to the Pi
  and do not plan to move it later.
- Start in **production mode**; the rules in this repo replace the default
  deny-all rules at deploy time.

The app and the bridge both expect the database created this way. The bridge
uses the Admin SDK (rules bypassed); the PWA is constrained by `firestore.rules`.

## 4. Authentication

1. **Build → Authentication → Get started.**
2. **Sign-in method → Google → Enable**, pick a project support email, save.
3. **Settings → Authorized domains** must list every hostname the app is served
   from:
   - `<project-id>.web.app`
   - `<project-id>.firebaseapp.com`
   - `localhost` (development)
   - `<your-domain>` once the optional custom domain is attached
   - `<project-id>.firebaseapp.com`/`web.app` preview channels, if you use them

Anyone can authenticate; data access is controlled by the allowlist (§9).

## 5. Register the web app and copy its config

1. **Project settings → General → Your apps → Web (`</>`).**
2. Register the app (nickname only; no Hosting setup needed here).
3. Copy the `firebaseConfig` object from **SDK setup and configuration**.
4. Put it in `web/firebase-config.js`:

   ```bash
   cp web/firebase-config.example.js web/firebase-config.js
   ```

   Fill in `apiKey`, `authDomain`, `projectId`, `storageBucket`,
   `messagingSenderId`, `appId`. These values are not secrets (Auth + rules
   enforce access), but the real file stays out of the public repo.

5. **Generate the Web Push certificate:** **Project settings → Cloud Messaging
   → Web Push certificates → Generate key pair**. Copy the public key into the
   `vapidKey` export in `web/firebase-config.js`.

   Leaving the `<public Web Push key>` placeholder disables the notification
   opt-in with a clear in-app message (the card says push isn't configured); it
   does not break the rest of the app.

## 6. Local configuration

### Copy the templates

```bash
cp -r private.example private
cp private/bridge.env.example private/bridge.env
cp private/acl.txt.example private/acl.txt
cp web/firebase-config.example.js web/firebase-config.js
chmod 600 private/bridge.env private/acl.txt
```

`private/service-account.json.example` is reference only — the real key from §7
replaces it. Every template maps to exactly one real file:

| Template                                       | Real path                      | Purpose                                                              |
| ---------------------------------------------- | ------------------------------ | -------------------------------------------------------------------- |
| `private.example/bridge.env.example`           | `private/bridge.env`           | Charger host, key path, poll intervals (read by systemd + `acl.py`)  |
| `private.example/acl.txt.example`              | `private/acl.txt`              | Allowlist, one Google email per line; synced to `users/{uid}` grants |
| `private.example/service-account.json.example` | `private/service-account.json` | Bridge Admin SDK key (§7)                                            |
| `web/firebase-config.example.js`               | `web/firebase-config.js`       | Web app config + `vapidKey` (§5)                                     |
| — (create it)                                  | `.firebaserc`                  | Optional default project id for the guard and the CLI                |

`private/bridge.env` must at minimum set the charger and the key:

```bash
CHARGER_HOST=192.168.0.145
FIREBASE_SERVICE_ACCOUNT=private/service-account.json
```

With `CHARGER_USER` unset on the Pi, `CHARGER_HOST` is the bootstrap address: once the app has saved an address
in its **Charger connection** card (`settings/current.charger_host`), that value wins at startup and
at runtime, so a DHCP lease change or a new charger no longer needs an env edit
or a redeploy. Clear the field in the app to fall back to `CHARGER_HOST`.

For a gateway that requires web-admin HTTP Basic auth, set `CHARGER_USER`
and `CHARGER_PASS` only in the gitignored `private/bridge.env`; keep the file
mode `600` (`chmod 600 private/bridge.env`). Do not enter the password in the
app, on the command line, or in Firestore. Leave `CHARGER_USER` unset for an
open gateway. With `CHARGER_USER` set, the service requires a valid local
`CHARGER_HOST` and ignores the app's charger address. Optional poll settings
are `STATUS_INTERVAL`, `CONFIG_INTERVAL`, `SCHEDULE_INTERVAL`,
`SCHEDULE_RECONCILE_INTERVAL`, `COMMAND_INTERVAL`, `SETTINGS_INTERVAL` (see
`pi/README.md`). Relative key paths resolve from the repo root.

`private/acl.txt` is a plain list — comments and blank lines ignored:

```text
# one Google account per line
<owner@example.com>
```

### Select the project

The deploy scripts pass `--project "$FIREBASE_PROJECT"`, so export it in every
shell that deploys:

```bash
export FIREBASE_PROJECT=<project-id>
```

Alternatively create `.firebaserc` (gitignored) for the CLI and the guard:

```json
{
  "projects": { "default": "<project-id>" }
}
```

`FIREBASE_PROJECT` wins when both are present.

### The deploy guard

`scripts/check-firebase-project.mjs` runs as the `predeploy*` hook of every
`npm run deploy*` script. It refuses to deploy when the target project and the
service-account key belong to different projects — the failure mode it prevents
is shipping another app's rules or hosting into this project (or the reverse).
The hosting-capable scripts (`deploy`, `deploy:dry-run`, `deploy:hosting`) pass
`--require-web-config`, which additionally refuses to start when
`web/firebase-config.js` is missing or still has the example Firebase app
values, so a clone without its gitignored deployment config cannot replace the
live PWA with the setup fallback. The Firestore-only scripts (`deploy:rules`,
`deploy:indexes`) do not pass the flag: they publish nothing from `web/`, so
they run in a checkout without that file.

- **Target:** `FIREBASE_PROJECT`, else `.firebaserc` → `projects.default`.
- **Key:** `GOOGLE_APPLICATION_CREDENTIALS`, else `private/service-account.json`.
- **Web config** (`--require-web-config` only): `web/firebase-config.js` must
  exist and its Firebase app fields must not contain the example placeholders.
  The `<public Web Push key>` value may remain when notifications are
  intentionally disabled.
- A missing key prints a warning and continues (the Firebase CLI's own auth then
  decides); a mismatched key blocks the deploy with an explanation.
- `--force` is not a fix. Correct the target or the key.

Check it by hand before the first deploy (add `--require-web-config` to include
the web config check, which is what the hosting scripts run):

```bash
GOOGLE_APPLICATION_CREDENTIALS=private/service-account.json \
  FIREBASE_PROJECT=<project-id> \
  node scripts/check-firebase-project.mjs --require-web-config
```

Expected: `✔ deploy guard: <project-id> (key ... belongs to <project-id>)`.

## 7. Service accounts

Two keys are involved. A second key on the same service account works for both
jobs, but a dedicated deploy account is what keeps the Pi from holding deploy
permissions.

| Key                                                    | Used by                        | Roles                                                                                    |
| ------------------------------------------------------ | ------------------------------ | ---------------------------------------------------------------------------------------- |
| `private/service-account.json`                         | Pi bridge + `pi/acl.py`        | Cloud Datastore User, Firebase Authentication Viewer, Firebase Cloud Messaging API Admin |
| `private/deploy-service-account.json` (or a CLI login) | `npm run deploy:*` + the guard | Firebase Admin, Cloud Datastore Index Admin                                              |

Create the bridge key:

1. **Project settings → Service accounts → Generate new private key.** Save the
   JSON as `private/service-account.json`.
2. **IAM & Admin → IAM**: find that service account and grant the three roles
   above (Cloud Datastore User `roles/datastore.user`, Firebase Authentication
   Viewer `roles/firebaseauth.viewer`, Firebase Cloud Messaging API Admin
   `roles/firebasecloudmessaging.admin`). Or bind them with `gcloud`:

   ```bash
   gcloud projects add-iam-policy-binding <project-id> \
     --member="serviceAccount:<name>@<project-id>.iam.gserviceaccount.com" \
     --role="roles/datastore.user"
   ```

3. Create the deploy credentials the same way — a dedicated service account with
   Firebase Admin (`roles/firebase.admin`) and Cloud Datastore Index Admin
   (`roles/datastore.indexAdmin`) — and save its key as
   `private/deploy-service-account.json`.

If you would rather not keep a deploy key on disk, use `npx firebase login`
instead and set only `GOOGLE_APPLICATION_CREDENTIALS` when you want the guard to
verify a key (see §6). The guard is happy with either.

```bash
chmod 600 private/*.json
```

## 8. Deploy

From `main` on a clean tree, with the target project selected (§6) and
`GOOGLE_APPLICATION_CREDENTIALS` exported if you deploy with a key:

```bash
export GOOGLE_APPLICATION_CREDENTIALS=private/deploy-service-account.json

# Compiles rules and validates the release without publishing anything.
npm run deploy:dry-run

# Security rules (required before the app can read anything).
npm run deploy:rules

# Firestore indexes (one composite index; see the build-delay note).
npm run deploy:indexes

# The PWA at https://<project-id>.web.app
npm run deploy:hosting
```

`npm run deploy` runs all three targets at once. The `deploy:*` scripts use
`FIREBASE_PROJECT` when it is set and otherwise fall back to `.firebaserc`'s
default project; the guard resolves the target the same way. With neither set
the deploy fails, so exporting `FIREBASE_PROJECT` in every deploying shell
avoids ambiguity.

What gets published:

| Target  | Source                   | Notes                                                                                         |
| ------- | ------------------------ | --------------------------------------------------------------------------------------------- |
| Rules   | `firestore.rules`        | Compile errors abort the deploy and name the failing line                                     |
| Indexes | `firestore.indexes.json` | One composite index: `commands` (`type` ASC, `created_at` DESC)                               |
| Hosting | `web/`                   | SPA rewrite to `index.html`; `no-cache` and `Cross-Origin-Opener-Policy` headers on all paths |

Verify the release:

```bash
curl -sSI https://<project-id>.web.app/ | grep -Ei 'HTTP/|cache-control|cross-origin-opener-policy'
```

Expect `200`, `cache-control: no-cache, max-age=0, must-revalidate` and
`cross-origin-opener-policy: same-origin-allow-popups` (the popup sign-in needs
the last one). Then open the URL: the sign-in card appears, not a blank page.

### Index build delay

`npm run deploy:indexes` starts a build; it is not queryable until Firestore
reports it **Ready** (usually minutes, occasionally longer). Until then the
Advanced console's recent-commands query fails with `failed-precondition` and
the screen explains that the index is still building. Nothing is broken; reload
once the console shows the index as enabled.

### Rules deploys the command whitelist requires (#158)

The `ack_notification` command type is a **rules** change, not a hosting one.
After that change merges to `main`, deploy rules **before** the web build that
offers the Ack control (PR-6) is released, and after the bridge is deployed
(`sudo bash pi/install.sh`) — the bridge understands the type first, the rules
then allow clients to create it:

```bash
GOOGLE_APPLICATION_CREDENTIALS=private/chelevse-deploy-service-account.json npm run deploy:rules
```

Until rules are live, a client create of `commands/{id}` with
`type: "ack_notification"` is refused (the whitelist is the gate), so an app
build that offers the control before the deploy reports a permission error on
acknowledging rather than stranding a pending command. `npm run test:rules`
loads the same file into the emulator and covers the accept/deny shapes, so a
green local run is the pre-deploy check.

### Rules need the charger's ceiling document (#167)

The `set_current` rule enforces `status/config.max_current_soft`, read from that
document by the rule itself, instead of a hard-coded 6–48 A window. Two
consequences for a rules deploy:

- **Check the document first.** `status/config` must exist and carry an integer
  `max_current_soft` before the rules go live. An absent document, or one
  without that field, denies every `set_current` create — fail-closed, never a
  fallback ceiling. The bridge writes it within 60 s of a healthy start, so a
  long-running project already has it; a fresh or repaired project may not.
- **Rules can deploy on their own.** Unlike the `ack_notification` case above,
  this change has no bridge or web dependency: the bridge re-reads `/config`
  per command and rejects outside the soft limit regardless, and the deployed
  PWA already offers nothing above it. Rules alone, any time.

`npm run test:rules` covers the accept/deny shapes, including the absent-document
case, so a green local run is the pre-deploy check.

## 9. First sign-in and the allowlist

The allowlist is the only authorization layer, and a grant needs an existing
Firebase Auth user — so **the owner must sign in once before the first grant**.

1. Open `https://<project-id>.web.app`, sign in with Google, allow the popup.
   With no grant yet you land on **"You're not on the list"** — expected.
2. Add the account to `private/acl.txt`.
3. Run the sync (uses `private/bridge.env` + the bridge key):

   ```bash
   # Repo-local venv (no Pi needed):
   python3 -m venv pi/.venv
   pi/.venv/bin/pip install -r pi/requirements.txt
   pi/.venv/bin/python pi/acl.py
   ```

   On the Pi after §10, use the installer's venv instead:

   ```bash
   /opt/chelevse/pi/.venv/bin/python /opt/chelevse/pi/acl.py
   ```

4. Expect one line per address and a clean summary:

   ```text
   ok <owner@example.com> -> <uid>
   1 granted, 0 failed
   ```

   `failed <email>: must sign in once first (then rerun)` means step 1 has not
   happened for that account (or the address is mistyped). Fix it and rerun.

5. Reload the app (or tap retry on the blocked screen). The status tab loads and
   the header shows **Live**.

Add more people the same way: they sign in once, then the owner adds their
address and reruns `pi/acl.py`. To revoke, remove the address and run
`pi/.venv/bin/python pi/acl.py --prune` — the grant and that account's FCM
tokens are deleted, so revocation also stops push notifications. `--prune`
skips itself if any listed address failed to grant (a typo must not revoke the
real user); `--force-prune` overrides that.

## 10. The Pi

On the Pi, from a clone of the repo:

```bash
sudo apt update && sudo apt install -y git python3-venv rsync
git clone <repo-url> ~/ChelEVSE
cd ~/ChelEVSE
cp -r private.example private
cp private/bridge.env.example private/bridge.env
cp private/acl.txt.example private/acl.txt
# edit private/bridge.env (charger IP, key path)
# place private/service-account.json (the real key) and private/acl.txt
chmod 600 private/bridge.env private/service-account.json private/acl.txt
sudo bash pi/install.sh
```

The installer is idempotent: it preflights `private/bridge.env` and the key
named by `FIREBASE_SERVICE_ACCOUNT`, rsyncs `pi/` and `private/` to
`/opt/chelevse`, builds `/opt/chelevse/pi/.venv`, installs the systemd unit, and
enables + restarts `chelevse-bridge`. Re-run it after every merge that touches
`pi/` — never edit `/opt/chelevse` by hand.

Verify:

```bash
systemctl is-enabled chelevse-bridge   # enabled
systemctl is-active chelevse-bridge    # active
systemctl status chelevse-bridge --no-pager
sudo journalctl -u chelevse-bridge -n 50 --no-pager
```

Expect `active (running)`, a `bridge started` line, and no `error`, `failed`, or
traceback lines. Within one status interval, Firestore `status/current` gains an
`updated_at` and the app's status screen fills in. `schedule/current missing;
firmware schedule left untouched` is normal until a schedule is saved in the
app.

Reboot survival (also listed in `docs/VALIDATION.md`):

```bash
sudo reboot
# after it comes back
systemctl is-active chelevse-bridge
sudo journalctl -u chelevse-bridge -b --no-pager | tail -20
```

Expect `active` and a fresh `bridge started` line with no errors.

### Gateway web-admin authentication

Deploy the bridge while the charger is idle and before the gateway upgrade.
The startup journal reports the Pi's local configuration, not the gateway's
auth state: `charger authentication: disabled` when `CHARGER_USER` is unset
or `charger authentication: enabled (user '<user>')` when it is set, even to
an empty value. Configure the gateway's web-admin credential
(`www_username`/`www_password`) as part of the
[#156 firmware flash](https://github.com/ChrisUFO/ChelEVSE/issues/156), not the
bridge deployment. Use `openevseadmin` for `CHARGER_USER` if the firmware's
web username is blank. A blank web password leaves the HTTP API open.
For the #156 firmware, choose a username and password of at most 63 UTF-8 bytes
each (not 63 characters), with no colon in the username. A browser login can
accept credentials that exceed the firmware's Basic auth limit.
The Installer Tools/commissioning password is separate and does not protect
the REST API.

Update `private/bridge.env` in the checkout and retain mode `600`. Confirm the
file's `CHARGER_HOST` points to the intended gateway. From the checkout root,
use the installed interpreter with the checkout script, which reads the
checkout's `private/bridge.env`:

```bash
/opt/chelevse/pi/.venv/bin/python pi/probe_charger_auth.py
```

After redeploy, use `/opt/chelevse/pi/.venv/bin/python /opt/chelevse/pi/probe_charger_auth.py`
to check the installed copy of the env file instead. The unchanged service
uses systemd's `EnvironmentFile`. For the probe and direct bridge runs, use
simple one-line `KEY=VALUE` assignments: unquoted or single/double-quoted
without escapes, with `#`/`;` comments on their own lines. Comments must not
end with a backslash. This is not full systemd parsing. An unsupported
assignment, a comment ending in a backslash, or a bare CR, BOM, or NUL on any line
makes the probe refuse before sending requests, with a redacted line number.
A direct bridge run warns once and treats any continuation of a comment as
comment text for LF-terminated continuations only, like Bookworm's systemd.
Use `FIREBASE_SERVICE_ACCOUNT=path` with no surrounding whitespace: the
installer's separate path check does not trim the value like the probe's
fallback parser does. Use a hostname or canonical IPv4 for the probe and
for the authenticated Pi. Leave `CHARGER_HOST`, `CHARGER_USER` and
`CHARGER_PASS` unexported in the probe shell so it tests the file values.

The completion gate is **anonymous refusal plus authenticated success on
protected routes**. Require `401` or `403` without credentials and `200` with
credentials on each expected protected GET route. A `200` on both legs means
the route is open; a redirect, throttle or transport error is not a pass.
The probe reports malformed redirects as inconclusive without printing the
header and continues the remaining routes.
With `CHARGER_USER` unset, the probe reports only the anonymous leg, so it
can record which routes are open before a password exists. The probe issues
only GETs, lists unprobed mutations, and never touches Firestore or restarts
the gateway.

Redeploy on the next idle window to install the new env file. Confirm the
authentication-enabled startup line and that `status/current` advances. With
`WATCHDOG_ENABLED=true` (the default), inspect the `auth` field on the
`status/health` Firestore document: it should be `ok`, with no authentication
rejection in the journal. The field reflects the last conclusive evidence:
a valid `/status` 200 is `ok`
and clears the push latch; 401/403 or a locked 429 is `rejected`, with one push
and no restart; an unusable local credential is `invalid` until changed; no
user is `disabled`. Redirects, 404/5xx, malformed replies and timeouts do not
clear the credential state or independently change its published diagnosis. Health
publishes on state entry, auth change, restart attempt, failed-recovery/cap push
or retry. A failed full write can remain stale through sub-threshold failures
until a successful `/status` or an escalated publish/retry edge.
Deploy Hosting as well so installed PWAs pick up the revised address hint.

### 10.1 MQTT status transport (optional)

Status arrives event-driven when the charger publishes to a broker. The Pi is
the natural broker host (it is already on the charger's LAN and always on); the
bridge keeps HTTP for `/status` reconciliation, `/config`, `/schedule/plan`,
OTA and commands. The bridge **ships with `MQTT_ENABLED=false`** — provision the
broker and charger first, verify, then enable the flag.

The broker password lives only in gitignored `private/bridge.env` (and in
`/etc/mosquitto/passwd`, mode 0640 root:mosquitto). Do not paste it into a
terminal you are recording, an issue, or this repo.

**1. Broker on the Pi.**

```bash
sudo apt update && sudo apt install -y mosquitto mosquitto-clients
# Prompts once for the password: this is the only place it is typed.
sudo mosquitto_passwd -c /etc/mosquitto/passwd <mqtt-user>
# mosquitto_passwd -c writes root-only 0600; the broker reads it as `mosquitto`.
sudo chown root:mosquitto /etc/mosquitto/passwd
sudo chmod 640 /etc/mosquitto/passwd
sudo -u mosquitto test -r /etc/mosquitto/passwd && echo "password file readable"
```

Skipping the `chown`/`chmod` leaves the broker unable to open its password file
(`Unable to open pwfile` / connections refused) even though the file exists.

Always let `mosquitto_passwd` **prompt** for the password. Its `-b` form takes
the password as an argument, which puts it in your shell history and in `ps`.

Create `/etc/mosquitto/conf.d/chelevse.conf` (LAN listener, authenticated only):

```conf
listener 1883 0.0.0.0
allow_anonymous false
password_file /etc/mosquitto/passwd
```

```bash
sudo systemctl enable --now mosquitto
sudo systemctl restart mosquitto      # survives a restart
systemctl is-enabled mosquitto        # enabled
systemctl is-active mosquitto         # active
```

Verify from the Pi: an anonymous subscribe must be refused
(`Connection Refused: not authorised`), and an authenticated publish/subscribe
must round-trip. Put the password in the shell once, without echoing it and
without writing it to history — `read -rs` reads it silently, or source the
gitignored env file once step 2 exists:

```bash
# Either (before private/bridge.env exists):
read -r -s -p 'broker password: ' MQTT_PASS; echo
# ... or, once it does (never echo the file or assign the value literally):
# set -a; . /opt/chelevse/private/bridge.env; set +a
```

```bash
mosquitto_sub -h <pi-host> -u <mqtt-user> -P "$MQTT_PASS" -t 'test/#' -C 1 -W 3 &
mosquitto_pub -h <pi-host> -u <mqtt-user> -P "$MQTT_PASS" -t 'test/hello' -m ok
```

`mosquitto_sub`/`mosquitto_pub` have no password-file option, so `-P` does put
the value in their argv for the second they run (visible to `ps`); the variable
never appears in the history text and the secret is still never typed into a
command. Do not put the expanded value in the command line yourself.

**2. Bridge credentials** (flag still off) in `private/bridge.env`, mode 0600:

```bash
MQTT_ENABLED=false
MQTT_HOST=<pi-host>
MQTT_PORT=1883
MQTT_USER=<mqtt-user>
MQTT_PASS=<broker password>
MQTT_TOPIC=chelevse
# Announce/Last Will filter (default shown; change only if the firmware does)
MQTT_ANNOUNCE_TOPIC="openevse/announce/#"
```

**3. Charger.** Point it at the broker over plain MQTT on the LAN. The password
is stored on the charger in plain text (like `www_password`) and is redacted
from `status/config` by the existing redaction list. Send the JSON on **stdin**
(`-d @-`), so the password is expanded into curl's input rather than its
arguments: it stays out of the shell history and out of `ps`.

```bash
set -a; . /opt/chelevse/private/bridge.env; set +a   # loads MQTT_PASS, no echo

curl -s -X POST http://<charger-host>/config \
  -H 'Content-Type: application/json' \
  -d @- <<JSON
{"mqtt_enabled":true,"mqtt_protocol":"mqtt","mqtt_server":"<pi-host>",
 "mqtt_port":1883,"mqtt_user":"<mqtt-user>","mqtt_pass":"$MQTT_PASS",
 "mqtt_topic":"chelevse"}
JSON
curl -s -X POST http://<charger-host>/restart \
  -H 'Content-Type: application/json' -d '{"device":"gateway"}'
```

After the reboot `/config` reports `mqtt_enabled: true`, the server/port/topic,
and `mqtt_user`; `/status` reports `mqtt_connected: 1`. From the Pi:

```bash
mosquitto_sub -h <pi-host> -u <mqtt-user> -P "$MQTT_PASS" \
  -t 'chelevse/#' -t 'openevse/announce/#' -v
```

Expect retained `chelevse/config`, `chelevse/override`, `chelevse/schedule`,
the per-field status topics (`state`, `amp`, `voltage`, `total_energy`, …), and
the retained `openevse/announce/<id>` message (`state: connected`; the same
topic carries `state: disconnected` as the Last Will, which the bridge consumes
as the watchdog's availability input — see
[VALIDATION M.11–M.13](VALIDATION.md#mqtt-transport-issue-44)).

**For the 60 s → 120 s upgrade (#277), stop before changing settings,
syncing the old checkout or running the installer.** Capture and save both
controlled 60 s windows, the installed source SHA and the active invocation's
logged cadence using the [request budget procedure](VALIDATION.md#gateway-request-budget-277).
If the running revision or either window cannot be verified, the controlled
baseline is missing; do not substitute historical counts. A fresh MQTT install
does not have a 60 s baseline unless one was collected separately.

**4. Enable the bridge.** Set `MQTT_ENABLED=true`, then redeploy the service:

```bash
sudo bash pi/install.sh
sudo journalctl -u chelevse-bridge -n 30 --no-pager
```

Expect `mqtt: enabled host=<pi-host>:1883 topic=chelevse …` and
`status source: mqtt (mqtt connected)`. `status/health` gains
`source: "mqtt"`, `mqtt_connected: true`; `status/current` keeps updating
from MQTT snapshots. `/status` reconciles every 120 s by default
(`MQTT_RECONCILE_SEC`); HTTP fallback remains 10 s. Boot and plug edges
can each add up to two confirmation rounds, 30 s apart, sharing a request
when both are due. Check for a pre-existing cadence override before
comparing the hourly `gateway totals` using the
[request budget procedure](VALIDATION.md#gateway-request-budget-277).

If no `config_version` is ever published (topic mismatch, charger-side MQTT off,
no retained version), the journal shows `config: mqtt subscribed but no
config_version observed; syncing over HTTP every 600s until one arrives` and
`status/config` is still refreshed — once on bootstrap, then every 10 minutes.

**5. Rollback.** Either switch alone is enough:

- Bridge: set `MQTT_ENABLED=false` in **this checkout's**
  `private/bridge.env`, then `sudo bash pi/install.sh`. That is the durable
  path: the installer rsyncs `private/` over `/opt/chelevse/private/`, so an
  edit of the deployed copy alone is undone by the next install. For an
  immediate rollback before you get to the checkout, set it in
  `/opt/chelevse/private/bridge.env` — the file the installed `bridge.py`
  reads — and `sudo systemctl restart chelevse-bridge`, then
  mirror the change into the checkout. Expect `mqtt: disabled (HTTP status
polling)` and the default 10 s/60 s/60 s HTTP status/config/schedule cadence;
  nothing else is redeployed.
- Charger: `POST /config {"mqtt_enabled": false}` + gateway restart. Publishing
  stops; the bridge falls back to HTTP on its next tick.

Mosquitto can keep running or be `disable --now`'d independently. Record Pi CPU
and RSS before and during the bake-in (`ps -o rss,%cpu -p <bridge pid>` and the
`mosquitto` process): the broker is expected to add a few MB and idle CPU.

## 11. Custom domain (optional)

1. **Hosting → Add custom domain**, enter `<your-domain>`.
2. Create the DNS records the console shows at your DNS provider:
   - `CNAME <subdomain> → <project-id>.web.app` (DNS-only if you use Cloudflare
     proxying — the proxy can break certificate issuance)
   - `TXT _acme-challenge.<subdomain>` with the token shown, for the certificate
3. Wait for the certificate to provision, then check:

   ```bash
   curl -sSI https://<your-domain>/ | head -5
   ```

4. Add `<your-domain>` to **Authentication → Settings → Authorized domains**.
   Without it, Google sign-in fails with `auth/unauthorized-domain` even though
   Hosting serves the app.

## 12. Troubleshooting

| Symptom                                                                            | Likely cause                                                                                                                       | Fix                                                                                                                                                                                                                                                                                                                                               |
| ---------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `npm run deploy:rules` fails with a rules compile error                            | Syntax or type error in `firestore.rules` (line number is printed)                                                                 | Fix the rule. `npm run test:rules` loads the same rules into the emulator and reports the same error; retry the deploy.                                                                                                                                                                                                                           |
| Advanced says a Firestore index "is still being built" / recent commands are empty | The composite index is still building (or `deploy:indexes` has not run)                                                            | Wait for **Ready** under Firestore → Indexes, then reload the app. No redeploy is needed.                                                                                                                                                                                                                                                         |
| `auth/unauthorized-domain` or a popup that closes with no error                    | The hostname is not an authorized Auth domain, or the COOP header is missing                                                       | Add the domain under Auth → Settings → Authorized domains and deploy Hosting (the header comes from `firebase.json`).                                                                                                                                                                                                                             |
| Sign-in popup blocked, or sign-in works in Chrome but not the installed PWA        | Popup blocked; the redirect fallback is unreliable in installed PWAs                                                               | Allow popups for the site and use the popup path. `Cross-Origin-Opener-Policy: same-origin-allow-popups` must be deployed.                                                                                                                                                                                                                        |
| `acl.py` prints `must sign in once first`                                          | The account has never authenticated, so no uid exists                                                                              | Sign in once at the app URL, then rerun `pi/acl.py`.                                                                                                                                                                                                                                                                                              |
| Grant applied but the app still says "You're not on the list"                      | Stale access check / wrong account                                                                                                 | Reload the app (or tap retry); confirm `users/{uid}.allowed == true` and that you are signed in as the listed address.                                                                                                                                                                                                                            |
| Firestore creation asks for billing / `PERMISSION_DENIED` on writes                | Blaze not enabled, or the database is in Datastore mode                                                                            | Enable billing and create a **Native mode** database. The location is permanent.                                                                                                                                                                                                                                                                  |
| Bridge journal: `No route to host` / `ConnectionError` to the charger              | The charger is off, on another network, or the configured address is wrong                                                         | Ping the charger from the Pi. If `CHARGER_USER` is unset, fix the saved address in **Charger connection**. If it is set or there is no saved address, fix `CHARGER_HOST` in `private/bridge.env` and rerun `sudo bash pi/install.sh`. To restore app overrides, remove the `CHARGER_USER` assignment rather than leaving it blank, then redeploy. |
| App banner says "Bridge offline" (not "Charger offline")                           | No status write past the state-aware staleness bound (>150 s while charging, >12 min idle) — the Pi or its Firebase access is down | `systemctl is-active chelevse-bridge`; `journalctl -u chelevse-bridge -n 50`.                                                                                                                                                                                                                                                                     |
| App banner says "Charger offline" while the Pi is healthy                          | A status poll failed (`charger_online: false`), including when the charger refuses authentication                                  | Look for `charger authentication rejected` (HTTP 401/403 or locked 429) in the bridge journal and run the [auth probe](#gateway-web-admin-authentication). If the charger is not answering, check power/Wi-Fi. The banner clears on the first good poll.                                                                                          |
| Deployed changes do not appear in the browser                                      | Service-worker shell cache (cache-first), or an open tab keeps old modules                                                         | Close/reopen the tab (a reload fetches the new shell: `index.html`, `sw.js` and `firebase-config.js` are `no-cache`). If you changed shell files, bump `CACHE` in `web/sw.js` as part of that change.                                                                                                                                             |
| Notification opt-in says push isn't configured                                     | `vapidKey` is still the placeholder                                                                                                | Generate the Web Push certificate (§5) and put the key in `web/firebase-config.js`, then redeploy Hosting.                                                                                                                                                                                                                                        |

Next: check the deployment against [VALIDATION.md](VALIDATION.md).
