# Daily AI news

A free daily email with new AI headlines in four categories: model releases, research papers,
general news, and tools. Each email links to a full report page with summaries, hosted on GitHub Pages.

Runs every day at 8:00 AM Cairo time on GitHub Actions. No email is sent on days with nothing new.

## Setup

1. **Gmail app password.** On the sending Google account, turn on 2-Step Verification, then create an
   app password at https://myaccount.google.com/apppasswords.
2. **Repository secrets** (Settings → Secrets and variables → Actions → New repository secret):
   - `GMAIL_ADDRESS`: the Gmail address that sends the email
   - `GMAIL_APP_PASSWORD`: the 16-character app password
   - `REPORT_TO`: where the report goes (comma-separated for several)
3. **GitHub Pages** (Settings → Pages): Source "Deploy from a branch", branch `main`, folder `/docs`.
4. **Test run:** Actions → Daily AI news → Run workflow.

## Changing sources

Edit the `SOURCES` list in `news.py`. Each source has a category (`models`, `research`, `general`, `tools`)
and a kind: `rss` for feeds, `page` for news pages without a feed, or the Hugging Face API collectors.

Local preview without sending email: `DRY_RUN=1 python news.py`, then open `email_preview.html`.
