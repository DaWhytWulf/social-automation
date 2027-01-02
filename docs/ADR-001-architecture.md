# ADR-001: Local social media scheduler with a Claude MCP link

**Status:** Accepted (Google Drive support removed 2027-01-02: local files only, see postzen-analysis.md)
**Date:** 2027-01-01
**Deciders:** Karan

## Context
One place to schedule posts to YouTube, a Facebook Page and Instagram, from local files or Google Drive,
driven by Claude. Facts from the platform docs (checked 2027-01-01, Graph API v27.0):

- YouTube `videos.insert` supports `status.publishAt` (video must be `private`). YouTube publishes by itself.
  Default quota: 100 uploads/day per project. Scope `youtube.upload`.
- Facebook Page posts support `published=false` + `scheduled_publish_time` (10 min to 30 days ahead).
  Page Reels support `video_state=SCHEDULED` (10 min to 29 days). Facebook publishes by itself.
- Instagram has no scheduling parameter. The app must publish at the set time.
  Reels/videos can be uploaded from a local file (resumable upload, Facebook Login for Business).
  Images need a public `image_url` (JPEG). Limit about 50 API posts per 24 h.

## Decision
A local Python app with four parts:
1. **Core library** (`socialauto/`): SQLite queue, token store, one client per platform, Drive fetcher.
2. **Worker**: a loop that picks up due jobs. YouTube and Facebook jobs are sent as soon as they are queued
   (native scheduling), so the PC can be off at post time. Instagram jobs are published by the worker at
   the set time, so the PC must be on then.
3. **MCP server** (stdio): tools for Claude to list accounts, schedule, list, cancel and retry posts.
4. **Dashboard** (FastAPI on 127.0.0.1): connect accounts, see and cancel the queue.

Secrets (OAuth client secrets, refresh tokens, page tokens) live in Windows Credential Manager via `keyring`,
never in the repo or SQLite.

Instagram images get a public URL from a one-time, random, expiring route on the local server
(`/m/<token>`), reached through a public base URL (for example a Cloudflare quick tunnel) set in config.

## Options Considered

### Option A: Local app + MCP (chosen)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Medium |
| Cost | Free (API quotas only) |
| Scalability | Enough for one creator (tens of posts/day) |
| Familiarity | Python, same as other tools on this PC |

**Pros:** direct Claude control, files never leave the PC except to the platforms, no subscription.
**Cons:** Instagram needs the PC on at post time; developer app setup on Google and Meta.

### Option B: Paid scheduler (Buffer, Later, Metricool)
**Pros:** no developer setup, posts while the PC is off.
**Cons:** monthly cost, no direct Claude link, files uploaded to a third party.

### Option C: Cloud-hosted version of Option A
**Pros:** Instagram posts with the PC off. **Cons:** hosting cost, secrets in the cloud. Possible later.

## Consequences
- Easier: Claude can schedule a whole campaign in one message; YouTube/Facebook survive the PC being off.
- Harder: Instagram image posts need the tunnel running at post time.
- Revisit: move the worker to a small server if missed Instagram posts become a problem.

## Action Items
1. [x] Core library, worker, MCP server, dashboard
2. [ ] Create Google Cloud project and Meta app (see SETUP.md)
3. [ ] First live test on each platform with a private/draft post
