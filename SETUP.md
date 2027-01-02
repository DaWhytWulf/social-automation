# Social Automation: setup

Schedules posts to your YouTube channels, Facebook Pages and Instagram accounts from files on this PC.
You (or Claude) add posts; a worker on this PC sends them. Links (Google Drive or any URL) are not
accepted: point Claude at the file on your PC. Each person signs in to the app and sees only their own
accounts and posts, and can connect several accounts per platform.

- Code and data: `E:\Karan's Projects\Social Automation` (queue database and cache in `data\`)
- Python environment: `D:\Claude\Claude Code Skills\tools\social-automation\venv`
- Sign-ins and tokens: Windows Credential Manager, entries starting with `social-automation`

## How posting works

| Platform | Who publishes at the set time | PC must be on at post time? |
|---|---|---|
| YouTube | YouTube (uploaded right away as private, goes public at the time) | No |
| Facebook Page | Facebook (scheduled on Facebook if 11 min to 29 days ahead) | No |
| Instagram | This app (Instagram's API has no scheduling) | **Yes** |

Limits from the platform docs (checked 1 Jan 2027): YouTube allows 100 uploads a day per Google project.
Facebook Reels are limited to 30 a day. Instagram is limited to about 50 API posts a day; Reels must be
3 s to 15 min, under 300 MB, and images must be JPEG under 8 MB (the app converts them).

## 1. Start the app

Double-click `start-socialauto.bat`. The dashboard opens at http://localhost:8765. Keep it running; closing it
stops the worker. To start it with Windows, run `install-startup.ps1` once (it adds a shortcut to your
Startup folder).

**Sign in.** The first user is `admin` with the password `admin`. Change it straight away (the dashboard
asks). An admin adds other people under **Users**, sets up the Google and Meta apps (steps 2 and 3), and
changes the settings. Everyone else only connects their own accounts and posts. Passwords are stored
hashed; five wrong tries lock a user name for a minute. Sign-ins last 14 days or until **Sign out**.

**Several accounts.** Under **Your accounts**, click **Add a YouTube channel** again to add a channel from
another Google account (Google shows its account chooser). One **Add Facebook Pages and Instagram** sign-in
brings every Page that Facebook person manages and the Instagram accounts linked to them; to add a
different Facebook person, sign out of Facebook in the browser first. Each channel, Page or Instagram
account can be disconnected on its own. When several accounts of one platform are connected, pick the
account in the post editor, or tell Claude which one.

## 2. Connect Google (YouTube)

1. Go to https://console.cloud.google.com and create a project (for example "Social Automation").
2. In **APIs & Services > Library**, enable **YouTube Data API v3**.
3. In **Google Auth Platform** (OAuth consent screen): choose External, fill in the app name and your email,
   and add yourself under **Test users**. Add every Google account that anyone will connect: while the app
   is in testing mode only test users can sign in (up to 100).
4. Under **Clients**, create an OAuth client of type **Web application**. Under **Authorized redirect URIs**
   add exactly: `http://localhost:8765/auth/google/callback`
5. Download the client JSON, open it in Notepad, copy everything and paste it into the Google box on the
   dashboard. Click **Save client**, then **Connect Google** and sign in with the account that owns the channel.
6. While the consent screen is in **Testing**, Google makes you sign in again every 7 days. To avoid that,
   click **Publish app** on the consent screen. For your own use you can skip Google's verification; you
   will see an "unverified app" warning when you sign in, which is expected.

The app asks only for: upload videos and read your channel name.

## 3. Connect Meta (Facebook Page and Instagram)

Before you start: your Instagram account must be a **Professional** (Business or Creator) account and
**linked to your Facebook Page** (Instagram app > Settings > Account type and tools; or Page settings > Linked accounts).

1. Go to https://developers.facebook.com/apps and create an app (Business type).
2. Add the **Facebook Login for Business** product. Under **Configurations**, create one with these
   permissions: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`, `publish_video`,
   `instagram_basic`, `instagram_content_publish`, `business_management`. Copy the **Configuration ID**.
   (Instagram can upload Reels from a local file only through Facebook Login for Business.)
3. In the login settings, add this under **Valid OAuth Redirect URIs**:
   `http://localhost:8765/auth/meta/callback`
4. From **App settings > Basic**, copy the **App ID** and **App secret**.
5. On the dashboard, fill in the Meta box (App ID, App secret, Configuration ID) and click **Save app**, then
   **Connect Meta**. Pick your Page (and its Instagram account) when Meta asks.

The app can stay in **Development** mode: it can then post for accounts that have a role on the app,
which includes you. Add every other Facebook person who will connect under **App roles > Testers**. No App Review is needed for your own Page and Instagram.

If Meta refuses the `http://localhost` redirect, note the exact message; the fix is an https tunnel for
the callback, which can be added.

## 4. Connect Claude

In Claude Code, run this once in a terminal:

```powershell
claude mcp add social-automation -s user -e "PYTHONPATH=E:\Karan's Projects\Social Automation" -- "D:\Claude\Claude Code Skills\tools\social-automation\venv\Scripts\python.exe" -m socialauto mcp
```

For Claude Desktop, add this to `claude_desktop_config.json` (Settings > Developer > Edit config) and restart it:

```json
{
  "mcpServers": {
    "social-automation": {
      "command": "D:\\Claude\\Claude Code Skills\\tools\\social-automation\\venv\\Scripts\\python.exe",
      "args": ["-m", "socialauto", "mcp"],
      "env": { "PYTHONPATH": "E:\\Karan's Projects\\Social Automation" }
    }
  }
}
```

Then ask, for example:
- "Schedule E:\Karan's Projects\BOM-YT\kailasa\post\final.mp4 on YouTube, Facebook and Instagram tomorrow at 7 pm with this caption..."
- "Check E:\Videos\roopkund.mp4 for Instagram and Facebook, then post it on Friday at 6:30 pm."
- "What's in the queue?" / "Cancel the Facebook post for Saturday."

Claude acts for one app user, `admin` unless you set `SOCIALAUTO_USER` in the MCP server's `env`
(for example `"SOCIALAUTO_USER": "bob"`). It sees and posts only to that user's accounts.

Claude's tools: `list_accounts`, `schedule_post`, `list_posts`, `get_post`, `cancel_post`, `reschedule_post`,
`retry_post`, `check_media`. The worker (step 1) must be running for anything to be sent.

**File checks.** Before a post is queued, the app reads each file (with FFmpeg's `ffprobe`) and checks it
against each network's published limits: video length, file size, frame rate, codec, resolution and shape,
image shape, and Instagram's caption, hashtag and mention limits. Problems that the network would reject
stop the post and come with a fix; recommendations come back as notes. Claude can run `check_media` first.
`ffprobe` is found on PATH or in `D:\Claude\Claude Code Skills\tools\FFmpeg\`; set `SOCIALAUTO_FFPROBE`
to another path, or to `off` to skip video checks.

## 5. Instagram image posts (optional)

Instagram fetches images from a public web address; it cannot take an image file directly (Reels and
videos don't need this). The app serves each image once, under a random link that expires, from port 8766
only. You need a public https address that forwards to it. Two options:

- **Cloudflare quick tunnel** (free, no account): download `cloudflared.exe` from Cloudflare into
  `D:\Claude\Claude Code Skills\tools\cloudflared\`, then put its path in the dashboard's Settings box. The app
  opens the tunnel only while an Instagram image is being posted, then closes it.
- **Your own tunnel or server** that forwards to `http://127.0.0.1:8766`: put its https address in
  "Public link for Instagram images".

## 6. First test

Schedule a YouTube video 15 minutes ahead and check in YouTube Studio that it shows as scheduled. Schedule a
Facebook text post 15 minutes ahead and check Meta Business Suite > Planner. Then schedule an Instagram Reel a few
minutes ahead with the worker running.

## Day-to-day

- The dashboard shows the queue by day. Statuses: Waiting, Uploading, Scheduled on platform, Published,
  Failed (with the reason), Cancelled.
- Failed posts are retried twice, 5 and 10 minutes apart, then marked Failed. Retry from the dashboard or ask Claude.
- Cancelling a post already scheduled on Facebook deletes it there. A YouTube video already uploaded has to be
  deleted in YouTube Studio (the app has upload-only access).
- Keep scheduled files where they are until the post is out; the app reads them from that path at send time.
- Log file: `data\socialauto.log`.

## Tests

```powershell
& "D:\Claude\Claude Code Skills\tools\social-automation\venv\Scripts\python.exe" -m pytest -q -p no:cacheprovider tests
```
