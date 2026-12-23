# struja-srbija ⚡

Watches the planned power outages (*planirana isključenja*) published by
[Elektrodistribucija Srbije](https://elektrodistribucija.rs) and sends free push
alerts. No server, no database. Unofficial project.

- `scraper.py` reads the outage pages every 2 hours in GitHub Actions
- `data/outages.json` is created by the first run and committed back to `main`
- `index.html` is the website, published to GitHub Pages by the same workflow

## Setup (about 10 minutes)

### 1. Create the repository

Create a **public** repository named `struja-srbija` with default branch `main`
(public repositories get free Actions minutes and Pages). Add these files,
keeping their paths:

```
.github/workflows/update.yml
index.html
scraper.py
requirements.txt
README.md
LICENSE
```

In the web editor use **Add file → Create new file** and type the full path,
for example `.github/workflows/update.yml`; GitHub creates the folders.

### 2. Allow publishing

- **Settings → Pages → Build and deployment → Source: GitHub Actions**
- **Settings → Actions → General → Workflow permissions: Read and write**

The workflow deploys the site itself because a commit pushed with the workflow's
`GITHUB_TOKEN` does not rebuild a "deploy from a branch" Pages site.

### 3. ntfy alerts

1. Pick a long, hard-to-guess topic, e.g. `struja-obrenovac-7f3k9q2m`.
   Anyone who knows a topic can read it **and post to it**.
2. **Settings → Secrets and variables → Actions → Variables → New repository
   variable**: `NTFY_TOPIC`. A *variable* is shown on your website so visitors
   can subscribe. To keep the topic private, add it as a *secret* instead.
3. Install ntfy ([Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy),
   [iPhone](https://apps.apple.com/app/ntfy/id1625396347)), tap **+**, enter the
   topic (server `ntfy.sh`) and allow notifications.

### 4. Choose what you want to hear about (recommended)

| Name | Type | Example |
|---|---|---|
| `WATCH_MUNICIPALITIES` | variable or secret | `Obrenovac` |
| `WATCH_STREETS` | secret (it hints where you live) | `Miloša Obrenovića, Vojvode Mišića` |
| `REGIONS` | variable | `beograd,novi_sad,nis,kragujevac,kraljevo` |

- Separate several values with commas. Latin and Cyrillic both work.
- An alert is sent if **either** list matches. To get only your street, leave
  `WATCH_MUNICIPALITIES` empty.
- With both empty you get **every** outage in the enabled regions.
- `REGIONS` empty means Belgrade only. You can also edit `"enabled"` in
  `scraper.py`.

### 5. Telegram (optional)

1. In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot` and
   copy the token.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
   Do not share that URL, it contains the token.
4. Add **secrets** `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

### 6. First run

**Actions → Update outages → Run workflow.** Then check:

- The *Scrape and notify* step logs a row count for each page.
- Your phone gets one "struja-srbija je aktivna" message. Existing outages are
  not sent one by one; only ones that appear later are.
- The site is at `https://<user>.github.io/struja-srbija/`.

## How alerts behave

- Each outage has an ID made from date, municipality, time and streets, so it is
  alerted once. If EDS edits the street list, it is sent again.
- More than 8 new matches in one run are combined into digest messages.
- A failed delivery is retried on the next run. If one of two channels succeeds,
  it counts as delivered.
- ntfy.sh has free-tier rate limits, and GitHub runners share IP addresses, so
  an occasional delayed alert is possible.

## Troubleshooting

| Symptom | What to do |
|---|---|
| "No page could be read" | Read the HTTP status in the log. The site may be down or refusing GitHub's servers. If it persists, run the scraper from a home computer in Serbia. |
| `unrecognised page layout` | EDS changed its HTML; update `parse_rows`. |
| Deploy step fails | Check that Pages source is **GitHub Actions**. |
| Runs are late | GitHub's scheduler can delay cron jobs. |
| Schedule stopped | GitHub may disable schedules in inactive repositories; re-enable it under Actions. |

## Run locally

```bash
pip install -r requirements.txt
python scraper.py
python -m http.server 8000   # open http://localhost:8000
```

## Sudden faults

There is no live feed for unplanned faults. Call **0800 360 300**
(Belgrade 011 395 7777, Obrenovac 011 8721 007).

## License

MIT
