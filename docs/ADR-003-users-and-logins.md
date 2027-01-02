# ADR-003: App users, sign-in, and several accounts per platform

**Status:** Accepted
**Date:** 2027-01-02
**Deciders:** App owner
**Builds on:** [ADR-001](ADR-001-architecture.md)

## Context

Until now the dashboard had no sign-in: anyone at the PC who opened `http://localhost:8765` saw every
account and post. The app also kept one Google sign-in and one Meta sign-in, so connecting a second
Google account replaced the first.

The owner wants:

- every user to sign in to the app first (the first user is `admin` / `admin`);
- each user to see only their own connected accounts and posts;
- several accounts per platform for each user.

Constraints: pilot phase at $0, the app runs on 127.0.0.1 on each user's PC, no new packages if avoidable.

## Decision

1. **Users** live in the SQLite database (`users` table). Passwords are stored as salted scrypt hashes
   (Python's `hashlib.scrypt`, no new package). The first start creates `admin` / `admin` as an admin.
   Admins add, remove and reset users in the dashboard; there is no public sign-up.
2. **Sessions**: signing in sets an `HttpOnly`, `SameSite=Lax` cookie (Lax, so it comes back on the
   redirect from Google or Facebook sign-in) holding a random token. Only a
   SHA-256 of the token is stored (`sessions` table), so the database alone cannot be used to sign in.
   Sessions last 14 days or until sign-out. The existing per-start page token (`x-token` header) stays
   as cross-site protection on every `/api` call. Five wrong passwords for a user name lock it for a minute.
3. **Logins**: each Google or Meta sign-in is a row in `logins` (owned by one user). Its OAuth token is
   in Windows Credential Manager under a key that names the login (`google_token:<login>`,
   `meta_user_token:<login>`, `meta_pages:<login>`). Connecting again adds a login instead of
   replacing one; signing in again with the same Google channel or Facebook person refreshes that login.
4. **Accounts** (channels, Pages, Instagram accounts) belong to a user and a login:
   primary key `(user_id, platform, account_id)`. Posts carry `user_id`. The worker still runs all
   users' posts, and finds the token through the post's account and its login.
5. **App credentials and settings** (Google OAuth client, Meta app, time zone, public link) stay shared
   and only admins can change them.
6. **Claude (MCP)** acts for one user, named by `SOCIALAUTO_USER` in `.mcp.json` (default `admin`).

Existing data moves to `admin`: accounts, posts, and the saved Google and Meta tokens (renamed to the new keys).

## Options considered

| Option | Complexity | Cost | Fit |
|---|---|---|---|
| A. Users and sessions in the local SQLite database (chosen) | Low | $0 | Works offline, no new package |
| B. Windows account as the login (no app password) | Low | $0 | Does not give separate users on one Windows account |
| C. Hosted login (Firebase Auth, Auth0) | Medium | Free tier | Needs a cloud project and internet; premature before ADR-002 |

## Consequences

- Easier: several YouTube channels, Pages and Instagram accounts per user; several people on one copy.
- Harder: every query now filters by user; tests must sign in.
- Limits from the platforms, not the app: each Google account must be a test user of the Google app
  (testing mode, up to 100); each Facebook login must be a tester of the Meta app (development mode).
  Meta remembers the browser's Facebook session, so adding a second Facebook login needs a sign-out of
  Facebook first.
- `admin` / `admin` is weak. The dashboard asks to change it; the app only listens on 127.0.0.1.
- Revisit when moving to the cloud (ADR-002): sessions and users would move with it.
