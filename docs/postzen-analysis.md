# PostZen review and plan for our free pilot

Reviewed 2027-01-02: public site (postzen.dev), pricing, developer docs (docs.postzen.dev), and the signed-in app (app.postzen.dev) on a Free account with one Instagram account connected. Nothing was posted or changed during the review.

Goal: build our own product that does the same job better, free for a few pilot users, at $0 running cost. We build our own design and code; we do not copy PostZen's branding, text or layout.

## 1. What PostZen is

A social media scheduler built for AI assistants. You connect accounts once, then post, schedule, read analytics and answer comments and DMs from Claude, ChatGPT or other AI tools, or from their dashboard or API.

- **Networks (11):** Instagram, Facebook, YouTube, TikTok, LinkedIn, X, Threads, Bluesky, Pinterest, Telegram, and Google Business Profile (marked new).
- **AI connection:** hosted MCP server with 74 tools. Sign-in by OAuth (consent screen with Read & Write or Read Only, and all profiles or chosen profiles) or by API key. Keys are shown once and stored hashed.
- **Developer side:** REST API, SDKs (Node, Python), CLI, webhooks, OpenAPI spec, white label for agencies.

### Pricing

| Plan | Price | Posts | Accounts | Comment-to-DM runs |
|---|---|---|---|---|
| Free | $0 | 10 a month | 2 | 100 a month |
| Starter | $29 a month | Unlimited | 5 | 5,000 a month |
| Pro | $49 a month | Unlimited | 20 | Unlimited |
| Scale | $149 a month | Unlimited | 100 | Unlimited |

Every plan has every feature; plans differ only in limits. Extra accounts are $3 a month each. X API use is billed at cost on top.

## 2. The app, screen by screen

| Screen | What it does | Notes |
|---|---|---|
| Onboarding | 5-step checklist: how you heard about them, how you will use it, copy an API key for your coding agent, connect a test account, send a first post. "Finish setup 3/5" stays pinned in the sidebar. | Good: short, resumable, shows progress. Two of the five steps are marketing questions. |
| Connections | Cards per connected account with profile tag, disconnect, and a switch between Instagram Login and Facebook ("Unified") Login. Filters by profile, platform, status. "New connection" opens a side panel listing all 11 networks, grouped under a chosen profile. | Clean. Profiles group accounts by brand or client. |
| Posts | Grid, List and Calendar views; filters for status, platform, profile, date; "Create post"; "Import CSV". | The grid showed empty skeleton boxes while loading. |
| Composer | Left: pick accounts, one media area (images, video, PDF, drag and drop), one caption, then a collapsible section per network. Right: live preview of how each network will show the post. "When to post": Schedule, Now, Queue, Draft, with date, time and time zone. | Instagram section: Feed, Story, Reel or Carousel; collaborators (max 3); first comment; tag people; different caption for this network; "AI-generated" label toggle. Caption counter per network (0/2,200). Weak spot: red validation errors appear as soon as an account is picked, before the user has typed anything. |
| Queues | Weekly time slots; new posts drop into the next free slot. | Empty state explains the idea well. |
| Analytics | Cards for engagement rate, views, followers, posts; charts for posts and likes by platform and over time; engagement totals (likes, comments, shares, saves, views, impressions, reach, clicks); best time to post heatmap; follower growth; top posts. Filters for platform, profile, source, period. | Rich. Most charts need weeks of data before they say anything. |
| Inbox | Messages (Instagram and Messenger threads), Comments, Automations (comment-to-DM by keyword, story replies), Contacts (tags, notes, subscribed flags). | Needs extra Meta permissions for messaging and comments. |
| API Keys, Webhooks, Settings | Keys with permission and last used; HTTPS webhooks for post and account events; profile, billing, connected apps. | Standard. |

### Overall UI/UX

- **Strengths:** calm, consistent layout (sidebar, page title, filter row, content); good empty states that explain each feature; per-network preview in the composer; every action also exists as an MCP tool, so Claude can do anything the dashboard can; mobile layout works.
- **Weaknesses we can beat:**
  1. Validation errors shown before the user has done anything.
  2. Loading shows blank skeleton cards with no sense of progress.
  3. Media must be uploaded into their cloud or given as a public URL; no check of the file against each network's rules before scheduling (length, aspect ratio, size), so problems surface late.
  4. Free plan is tight: 10 posts a month, 2 accounts.
  5. Analytics are generic charts; no plain-language "what worked and what to do next".
  6. Onboarding spends two of five steps on marketing questions.
  7. One caption field for all networks; per-network captions are hidden behind a toggle inside each section.

## 3. What we build for the pilot

Decisions already made: a few pilot users, everything free, $0 spend, no Google Drive links. Users post files from their own PC through Claude Code and our app.

### Networks

Start with what we already have: **YouTube, Facebook Page, Instagram.** Add others later only when a pilot user needs them (each needs its own developer app and review).

### Features, in build order

| Phase | Feature | Better than PostZen because |
|---|---|---|
| 1. Finish the core | Live test of YouTube, Facebook, Instagram with test accounts (SETUP steps 2 and 3). | (foundation) |
| 2. Local files only | Remove Drive support. Claude Code points at a file on the PC; the app posts it directly, no re-upload to a third party. | Files stay on the user's PC until they go to the network. |
| 2. Preflight check | Before scheduling, check each file against each network's rules (video length, aspect ratio, file size, format, caption length, hashtag count) and explain any problem in plain words, with a fix. | PostZen reports problems only after you pick accounts or after posting. |
| 3. Composer | Per-network captions side by side (not hidden behind toggles), live previews, first comment, Reel / Story / Feed / Carousel, collaborators, thumbnails for YouTube, errors shown only after the user acts. | Faster editing of multi-network posts; quieter validation. |
| 3. Posts views | Calendar, list, queue slots; drag a post to another day to reschedule. | Drag to reschedule. |
| 3. Approval | Claude creates posts as drafts by default; the user approves in the dashboard or in chat. | Safer default for an AI that can post. |
| 4. Profiles | Group accounts by brand (for example Bard of Millenia, Spirit Pixels). | Same as PostZen. |
| 4. Pilot install | One-click installer and guide for pilot users. | (needed for the pilot) |
| 5. Analytics | Per-post results after 1, 7 and 28 days, plus a plain-language weekly summary from Claude: what worked, what to post next, best times from the user's own data. | Advice, not only charts. |
| 6. Later | Inbox, comment replies, comment-to-DM. | Needs more Meta permissions; after the pilot. |

### How the pilot stays at $0

- **Google:** our Google Cloud project stays in testing mode; each pilot user is added as a test user (limit 100). No Drive permission any more, so no restricted-scope review. Sign-ins in testing mode expire after 7 days, so pilot users reconnect weekly.
- **Meta:** our Meta app stays in development mode; each pilot user is added as a tester and accepts the invite. No app review needed.
- **Hosting:** each pilot user runs the app on their own PC (as today). No server, no card. Instagram posts need that PC on at post time; YouTube and Facebook do not after the upload.
- **Known risk:** the Meta app secret and Google client secret would sit on each pilot user's PC. Acceptable only for a few trusted users; rotate both after the pilot. The paid phase moves to a hosted server (ADR-002) where secrets never leave our cloud.

### After the pilot (paid phase, not now)

Hosted multi-user service (ADR-002), Google verification and Meta app review, more networks, subscription plans.

## 4. Sources

- PostZen site and pricing: https://www.postzen.dev, https://www.postzen.dev/pricing
- PostZen docs: https://docs.postzen.dev, https://docs.postzen.dev/mcp, https://docs.postzen.dev/platforms
- PostZen app, signed in: https://app.postzen.dev (Connections, Onboarding, Posts, Composer, Queues, Analytics, Inbox, Automations, API Keys, Webhooks, Settings)
