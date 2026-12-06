# Daily AI news

A free daily email with new AI headlines in four categories: model releases, research papers,
general news, and tools. Each email links to a full report page with summaries, hosted on GitHub Pages.

Runs every day at about 8:00 AM Cairo time on GitHub Actions, with a catch-up run at about 9:40 AM in case
GitHub skips the first one (it sometimes drops scheduled runs when busy). No email is sent on days with
nothing new, and never twice in one day.

The same collectors also feed the **AI Radar** app (see below). That part is optional and separate: the
email works the same with or without it.

## Setup

1. **Gmail app password.** On the sending Google account, turn on 2-Step Verification, then create an
   app password at https://myaccount.google.com/apppasswords.
2. **Repository secrets** (Settings → Secrets and variables → Actions → New repository secret):
   - `GMAIL_ADDRESS`: the Gmail address that sends the email
   - `GMAIL_APP_PASSWORD`: the 16-character app password
   - `REPORT_TO`: where the report goes (comma-separated for several)
3. **GitHub Pages** (Settings → Pages): Source "Deploy from a branch", branch `main`, folder `/docs`.
4. **Test run:** Actions → Daily AI news → Run workflow.

## AI Radar app sync (optional)

`.github/workflows/app-sync.yml` runs every hour at :23. It collects from the same `SOURCES`, sends every
story to the app's Supabase database (new stories are added, known ones get fresh upvote and comment counts),
fetches article text for new stories, then asks the app's `pipeline` function to write AI summaries, send
breaking-news pushes and the morning brief. It never emails and never commits to this repository.

To turn it on, add two more repository secrets:

- `SUPABASE_URL`: the project URL, like `https://abcdefgh.supabase.co`
- `SUPABASE_SECRET_KEY`: a secret key from Supabase → Project Settings → API Keys (starts with `sb_secret_`)

Until both exist, each hourly run stops after a few seconds with a note. A wrong key or URL fails the run
(red X) so you notice; anything else (a slow site, the AI quota) is logged and retried next hour.

Run it locally: `pip install -r requirements-app.txt`, set the two variables, then `python news.py --app-only`.

## Changing sources

Edit the `SOURCES` list in `news.py`. Each source has a stable `id` (the app keys sources by it), a category
(`models`, `research`, `general`, `tools`) and a kind: `rss` for feeds, `page` for news pages without a feed,
or the Hugging Face API collectors. A new source appears in the app automatically.

Local preview without sending email: `DRY_RUN=1 python news.py`, then open `email_preview.html`.
