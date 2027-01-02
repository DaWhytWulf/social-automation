# ADR-002: Move the posting worker to Firebase / Google Cloud

**Status:** Proposed (draft for review, nothing built). Deferred to the paid phase; since 2027-01-02 Google Drive links are no longer supported, so read "Drive file" below as "uploaded file".
**Date:** 2027-01-01
**Deciders:** Owner of the YouTube, Facebook and Instagram accounts
**Builds on:** [ADR-001](ADR-001-architecture.md) (laptop version, Option C "cloud worker")

## Context

The laptop version works only while the laptop is on and awake:

- Instagram has no native scheduling, so the app must post at the set time itself. With the laptop off, Instagram posts are late.
- YouTube and Facebook are handed to the platform ahead of time, but only after the laptop has downloaded the Drive file and finished the upload.

The goal is to post on time with the laptop off, from Drive links or from files on the laptop, while Claude keeps scheduling through MCP as today.

What ties the current code to the laptop:

| Laptop dependency | Used for |
|---|---|
| SQLite file `data/socialauto.db` | post queue |
| Windows Credential Manager (keyring) | OAuth clients and tokens |
| Local media server + cloudflared tunnel | public image links for Instagram |
| FastAPI on localhost:8765 | dashboard and OAuth callbacks |
| Worker thread inside `serve` | posting at the right time |

The platform code (`platforms.py`, `media.py` Drive download, `scheduler.py` rules) has no laptop dependency and can be reused.

## Decision

Use one Firebase project (which is also a Google Cloud project) and keep the Python code:

```
Claude (laptop) ──MCP──> socialauto mcp ──HTTPS + API key──> [API function]
                                      (local files: upload to Storage first)
                                                              │
Browser ──> Firebase Hosting dashboard (Firebase Auth, owner only)
                                                              ▼
                                                        Firestore: posts, accounts
Cloud Scheduler (every 5 min) ──> Cloud Run job "tick" ──────┘
                                      │  reads tokens from Secret Manager
                                      │  downloads Drive file / Storage file
                                      └─> YouTube, Facebook, Instagram APIs
```

| Part | Laptop today | Cloud |
|---|---|---|
| Queue | SQLite | Firestore collection `posts`, same fields as the `posts` table |
| Secrets | Windows Credential Manager | Secret Manager, readable only by the worker's service account |
| Worker | thread in `serve` | Cloud Run job running `python -m socialauto tick` once per run, started by Cloud Scheduler every 5 minutes |
| Instagram images | local server + tunnel | Cloud Storage file + signed URL that expires in 15 minutes; tunnel code removed |
| Local files | read from disk when due | uploaded to Cloud Storage at scheduling time |
| Drive files | downloaded by the laptop | downloaded by the job |
| Dashboard | localhost | Firebase Hosting, sign-in with Firebase Auth, one allowed account |
| OAuth callbacks | localhost routes | HTTPS function on the real `https://<project>.web.app` address |
| Claude link | MCP server writing SQLite | same MCP server calling the API function |

### Why a Cloud Run job, not only Cloud Functions

- The worker downloads and uploads videos, which can take minutes. Cloud Functions event handlers are capped at 540 s and HTTPS functions at 3,600 s ([Firebase reference](https://firebase.google.com/docs/reference/functions/2nd-gen/node/firebase-functions.globaloptions.md)). Cloud Run job tasks default to 10 minutes and can be set much longer ([task timeout](https://docs.cloud.google.com/run/docs/configuring/task-timeout?hl=en)).
- A job runs the existing Python package unchanged in a container, so `platforms.py` and the tests carry over.
- Cloud Functions are still used for the two small HTTP pieces: OAuth callbacks and the API that Claude's MCP server calls.

### Why the MCP server calls an API instead of Firestore directly

Writing to Firestore from the laptop would need a service-account key with broad database access stored on the laptop. Instead, the API function checks one random API key (kept in Windows Credential Manager on the laptop, only its hash in the cloud), validates the post with the same `scheduler.schedule()` rules, and writes it. A leaked key can queue posts but cannot read tokens.

## Options considered

### Option A: Cloud Run job + Firestore + Secret Manager (chosen)

| Dimension | Assessment |
|---|---|
| Complexity | Medium: storage and secrets move behind interfaces; new API and dashboard hosting |
| Cost | Expected near zero for a few posts a day (see Cost) |
| Reliability | Posts within 5 minutes of the set time, laptop off |
| Code reuse | High: platform, media and scheduling logic unchanged |

**Pros:** laptop can be off; real https address for OAuth; no tunnel; same Python code and tests.
**Cons:** Blaze plan with a billing account; tokens live in the cloud; more moving parts to secure; Google Cloud CLI and Firebase CLI needed for deploys.

### Option B: Cloud Functions only (Python)

| Dimension | Assessment |
|---|---|
| Complexity | Medium |
| Cost | Similar |
| Reliability | Long video uploads risk the function time limit |

**Pros:** one product, simpler deploys. **Cons:** 540 s cap on event and scheduled triggers; large uploads may not finish.

### Option C: Always-on small VM (Compute Engine) running the current app as is

| Dimension | Assessment |
|---|---|
| Complexity | Low code change, higher upkeep (OS updates, disk, firewall) |
| Cost | A small VM is not free unless it fits a free-tier machine type (not checked) |

**Pros:** almost no code change. **Cons:** you maintain a server; keyring has no desktop vault on Linux, so secrets still need rework; a public server is a bigger attack surface.

### Option D: Stay on the laptop

**Pros:** nothing to build, no cloud costs. **Cons:** Instagram needs the laptop on at post time.

## Cost

Verified figures, us-central1 ([Cloud Run pricing](https://cloud.google.com/run/pricing?hl=sl)):

- Cloud Run jobs: first 240,000 vCPU-seconds and 450,000 GiB-seconds free each month per billing account.
- A tick every 5 minutes is about 8,640 runs a month. At roughly 5-10 s of 1 vCPU each when nothing is due, that is 43,000-86,000 vCPU-seconds, inside the free amount. Each video upload adds roughly its upload time.

Not yet verified (check before building):

- Cloud Scheduler free jobs per billing account and the price after.
- Secret Manager free versions and access operations.
- Cloud Storage free amount on Blaze and which regions it applies to.
- Firestore free reads/writes per day (the tick reads only due posts, so usage is small).

Expected total for a few posts a day: close to $0. Budget alerts do not cap spending ([Firebase pricing plans](https://firebase.google.com/docs/projects/billing/firebase-pricing-plans.md)), so a $5 alert is a warning only.

## Security

- **Dashboard:** Firebase Auth with one allowed Google account; Firestore and Storage rules allow only that user. The allowed email is a deploy setting, not in the public repo.
- **Tokens:** Secret Manager only. The worker's service account gets read access to those secrets and nothing else in Secret Manager. Tokens never go to Firestore or logs (`redact()` stays).
- **Instagram image links:** short-lived signed URLs (15 minutes), file deleted after posting.
- **API for Claude:** one API key, hashed in the cloud, rate-limited; posts validated server side.
- **OAuth:** `state` checked on both callbacks; redirect URIs only the `web.app` address.
- **Least privilege:** separate service accounts for the job and the functions; no service-account keys downloaded.
- **Repo:** the Firebase web config is public by design and is fine in the repo; no secrets, project IDs in config only. CodeQL, secret scanning and Dependabot keep running.
- **One worker only:** the laptop worker must be switched off at cutover so a post is never sent twice. `claim_post` becomes a Firestore transaction.

## Consequences

- **Easier:** Instagram on time with the laptop off; no tunnel; OAuth on a real https address (also avoids any Meta refusal of `localhost`).
- **Harder:** deploys need the Firebase and Google Cloud CLIs; debugging means reading Cloud logs; a billing account is required.
- **Still on the laptop:** scheduling with Claude, and uploading local files (the laptop must stay on until the upload to Storage finishes; Drive links need nothing).
- **Revisit:** Cloud Tasks per post instead of a 5-minute tick, if exact-minute posting matters.

## Build plan

Each step is a separate change with tests, reviewed on GitHub:

1. [ ] Finish the laptop version end to end (SETUP steps 2 and 3, one test post per platform). Confirms the platform code before moving it.
2. [ ] Put `db.py` and `vault.py` behind interfaces, keep SQLite and keyring as the laptop backends. No behaviour change.
3. [ ] Add Firestore and Secret Manager backends; test against the Firebase emulators.
4. [ ] `python -m socialauto tick` command; container; Cloud Run job; Cloud Scheduler every 5 minutes.
5. [ ] HTTPS functions: Google and Meta OAuth callbacks, and the API for Claude.
6. [ ] Dashboard on Firebase Hosting with Firebase Auth.
7. [ ] MCP server: call the API; upload local files to Storage with a signed upload URL.
8. [ ] Cutover: add the `web.app` redirect URIs in Google and Meta, reconnect accounts, stop the laptop worker, run one test post per platform.

**Tools needed (not installed, all go to `D:\Claude\Claude Code Skills\tools`):** Firebase CLI (npm, into the existing `npm-global` folder), Google Cloud CLI, and Java for the Firestore emulator. Each needs approval before install.

**Skills for the build:** engineering:architecture (this ADR and later changes), engineering:testing-strategy (emulator and job tests), engineering:deploy-checklist (cutover), security-review and engineering:code-review (each change on GitHub), frontend-design (hosted dashboard sign-in). Gap: no Firebase or Google Cloud skill is installed; the official docs are the reference.

## Open questions for the owner

1. Is adding a billing account (Blaze plan) OK?
2. Use a new Firebase project, or the existing one from the GiG site? A new one keeps the tokens and billing separate (recommended).
3. Is "within 5 minutes of the set time" good enough for Instagram?
