# Instagram message tester

Posts a batch of Instagram posts on a schedule and tracks which message performs best.
It runs free on GitHub, uses only Instagram's official API, and needs no server or paid tool.

- **posts.csv** is your batch: one row per post with the caption, picture, time and which message it tests.
- **media/** holds your pictures (JPEG) and videos (MP4).
- Every 15 minutes GitHub checks for posts that are due and publishes them.
- Once a day it pulls each post's results into **data/results.csv** and writes a plain comparison in **data/summary.md**.

> **This repository is public** (Instagram has to be able to download your pictures from it).
> Anyone with the link can see posts.csv, your pictures and the results. Only put things here
> that you're happy to post. Keep personal notes and internal Dio material somewhere else.

---

## One-time setup (about 45 minutes)

Every step below needs your hands, because it involves your accounts. Never paste a token
or password into a chat, an email or posts.csv. Tokens only go in GitHub's **Secrets** page.

### 1. Make the Instagram account a professional account
In the Instagram app: **Settings → Account type and tools → Switch to professional account**.
Pick **Business** or **Creator** (both are free). The account must be public.
You don't need a Facebook Page.

### 2. Create a Meta developer app
1. Go to <https://developers.facebook.com/apps> and log in (with Facebook; create a developer account if asked).
2. **Create App** → use case **Other** → app type **Business** → name it, e.g. "Dio post scheduler".
3. On the app's dashboard find **Instagram** and click **Set up**. This adds **API setup with Instagram login**.
4. Open **App roles → Roles**, add the Instagram account from step 1 as an **Instagram Tester**,
   then accept the invite in the Instagram app (**Settings → Website permissions → Apps and websites
   → Tester invites**; on some versions it's under **Account → Apps and websites**).
   Then open **Instagram → API setup with Instagram login**. Under **Generate access tokens**, click
   **Add account** and log in to that Instagram account.
5. Click **Generate token** next to that account, approve the permissions, and **copy the token**.
   Keep the browser tab open; you'll paste it in step 4.

You don't need App Review. Meta only requires it for apps that manage other businesses' accounts.
Meta's screens change often, so the button names may be slightly different.

### 3. Make this repository public
On GitHub, open this repository → **Settings** → scroll to **Danger Zone** → **Change visibility** →
**Public**. (Why: Instagram downloads each picture from a public link. Public repos also get
GitHub Actions for free with no minute limit.)

> Prefer to keep it private? See "Keeping the repo private" at the end.

### 4. Store the token as a secret
Repository → **Settings → Secrets and variables → Actions → New repository secret**.
- Name: `IG_ACCESS_TOKEN`
- Secret: paste the token from step 2.

### 5. Switch the schedule on
Repository → **Settings → Secrets and variables → Actions → Variables tab → New repository variable**.
Name `SETUP_DONE`, value `yes`. (Until you do, the 15-minute jobs stay switched off so you don't get failure emails during setup. Manual runs always work.)

### 6. Test it
1. Go to the **Actions** tab. If GitHub asks, click **I understand my workflows, go ahead and enable them**.
2. Click **Publish due posts → Run workflow** (leave "Dry run" ticked) → **Run workflow**.
   Open the run: it should say "Nothing due right now" or list what it would post.
3. Real test (this publishes a real post, so use something you're happy to keep or delete): add a row to posts.csv with `ready` = `yes` and `publish_at` = a few minutes from now
   (in Pacific time unless you change `config.json`). Within about 20 minutes it should appear on
   Instagram, and **data/published.csv** will show the link.

### 7. Let the token renew itself (recommended)
Instagram tokens expire after 60 days. The **Refresh Instagram token** workflow renews it every
Monday, but it needs permission to update the secret:
1. GitHub → your profile picture → **Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token**.
2. Name "ig scheduler secrets", expiration up to 1 year, **Repository access: Only select repositories** → this repo.
3. **Permissions → Repository permissions → Secrets: Read and write**. Nothing else.
4. Generate, copy, and add it as a repository secret named `GH_SECRETS_PAT` (same page as step 4).
5. Set a calendar reminder for a week before this GitHub token expires.

If you skip this, set a reminder every 50 days to generate a new token (step 2, item 5) and
replace the `IG_ACCESS_TOKEN` secret with it.

---

## Everyday use

### Add a batch of posts
1. Upload pictures: **media/** folder → **Add file → Upload files**. JPEG only, 1080 × 1350 (portrait)
   or 1080 × 1080 (square) works best. Videos for reels: MP4.
2. Edit **posts.csv**: click it → pencil icon to edit in the browser, or download it, edit it in
   Excel / Numbers / Google Sheets, export as CSV, and upload it back over the old one.
   - In Excel choose **CSV UTF-8** when saving, so emoji and accents survive.
   - Excel likes to rewrite dates. Typing them as `2026-12-15 09:00` is the safest; if Excel
     changes them, the **Check posts** run tells you. Avoid day-first dates like 15/12/2026.
3. Within a minute the **Check posts** workflow runs. A red ✗ means something needs fixing;
   open it to see which row and why.

### posts.csv columns

| Column | What to put |
|---|---|
| `post_id` | Any short unique name, e.g. `privacy-a`. Never reuse one. |
| `ready` | `yes` to post it. Anything else means draft; drafts are never posted. |
| `publish_at` | `2026-12-15 09:00` (24-hour) or `12/15/2026 9:00 AM`, in the time zone in config.json. |
| `type` | `image`, `carousel` (2–10 pictures), `reel`, or `trial_reel` (see below). |
| `media` | File name in media/, e.g. `kitchen.jpg`. Carousels: `one.jpg\|two.jpg`. A full public https link also works. |
| `caption` | The post text. Up to 2,200 characters and 30 hashtags. Each caption in the file must be unique, even by one word; that's how the tool makes sure nothing posts twice. |
| `message_group` | The message you're testing, e.g. `privacy`, `simplicity`, `multiroom`. |
| `variant` | `A`, `B`… for different wordings of the same message. |
| `alt_text` | Optional picture description for screen readers (single images only). |

The sample rows are all `ready` = `no`, so nothing posts until you say so. Replace the sample
pictures with real photos before you mark anything ready.

### Read the results
Open **data/summary.md**. It ranks each message by median engagement rate, and shows saves+shares
per 100 people reached. It only compares posts at least 72 hours old so that brand-new posts
don't look worse. **data/results.csv** has every number per post; open it in a spreadsheet.
Run **Actions → Update results → Run workflow** to refresh it right away.

### If something goes wrong
GitHub emails you when a run fails. **data/published.csv** shows each post's status:
- `published`: done, with the Instagram link.
- `failed`: it will retry on the next runs (up to 3 tries in total).
- `gave_up`: it failed 3 times. Read `detail`, fix the row, and post it with a new `post_id`.
- `missed`: GitHub didn't run for more than 6 hours after it was due, so it was skipped
  rather than posted at a strange time. Give it a new time and a new `post_id`.

To pause everything: **Actions → Publish due posts → ⋯ → Disable workflow**.

---

## Testing messages fairly

- Change one thing at a time. Use the same picture and the same time slot for A and B, so the caption
  is the only difference.
- Aim for at least 3 posts per message before calling a winner, and alternate the order
  (A, B, B, A…) so one message doesn't always get the better day.
- Differences under about 20% on a small account are usually noise.
- **Trial reels** (`type` = `trial_reel`) are shown only to people who don't follow the account.
  That makes them the cleanest head-to-head test for a new account. You can choose to share a
  winning trial reel to your followers later from the Instagram app.
- Saves and shares are a stronger signal than likes: people save and share what they want to come back to or pass on.

---

## Settings (config.json)

| Setting | Default | Meaning |
|---|---|---|
| `timezone` | `America/Los_Angeles` | Time zone for `publish_at`. Use a name from [this list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones). |
| `late_grace_hours` | 6 | Skip a post if GitHub ran this late. |
| `max_posts_per_run` | 3 | Safety cap per 15-minute run. Instagram allows 100 API posts a day. |
| `max_attempts` | 3 | Tries before giving up on a post. |
| `settled_after_hours` | 72 | Age before a post counts in the summary. |

## Keeping the repo private
Private repos can't serve pictures to Instagram and get 2,000 free Actions minutes a month.
To stay private: host pictures elsewhere and put their full https links in the `media` column
(Google Drive links don't work; a direct link from a web host or store, such as a Shopify Files
link, does), and change the publish schedule in `.github/workflows/publish.yml`
to `"7,37 * * * *"` (every 30 minutes) to stay within the free minutes.

## How it works (for anyone curious)
`scheduler/core.py` is a small Python program with no extra packages. It uses the
Instagram API with Instagram Login on `graph.instagram.com`: create a media container,
wait until Instagram has processed it, then publish it. Before posting, it checks the account's
recent posts for the same caption, so a post isn't published twice even if a run is interrupted. Run the tests with
`python -m unittest discover -s tests -t .` (they need Pillow).
