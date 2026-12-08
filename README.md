# University Notice Bot

[![CI](https://github.com/ShahriyarH10/university-notice-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/ShahriyarH10/university-notice-bot/actions/workflows/ci.yml)

A Telegram bot that watches the [AIUB notice board](https://www.aiub.edu/category/notices) and
sends every new notice to a chat, with the date, the full title, a short excerpt and a link.
It runs every 45 minutes on GitHub Actions, so there is no server to host.

Each message looks like this:

```
📄 adding-dropping-fall-2026-27.pdf                              (attached file, if any)

🗂️ #Registration  ·  📅 27 Sep 2026

Adding Dropping for Fall 2026-27

▎ ADDING & DROPPING
▎ [NO SECTION CHANGING]
▎ Date: Thursday, October 1 and Sunday, October 4, 2026. …      (tap to expand)

[ 🔗 Read full notice ]
```

- A **category hashtag** is guessed from the title: 🎓 #Admission, 📝 #Exams, 💰 #Scholarship_Aid, 💳 #Payments, 🗂️ #Registration, 💼 #Internship_Thesis, 🏖️ #Holiday, 🏆 #Events, 🛠️ #System, or 📢 #General. Tapping one in Telegram lists every notice with that tag. The rules live in `notice_bot/categories.py`.
- The excerpt is a **collapsible quote**, and the link is a **button**, so messages stay compact.
- **Attached files** (PDF schedules, seat plans, notices posted as images) are attached to the notice
  message itself, so nobody has to open the website. Up to 5 per notice. A notice with several files
  is sent as one album, all files first with the notice text under the last one; Telegram doesn't
  allow buttons on albums, so its link is part of the text.
  The notice becomes the file's caption, which Telegram limits to 1024 characters, so the excerpt
  may be shorter than for notices without files.
- Notices tagged **Exams, Registration or Payments are pinned** in the chat. The bot keeps at most
  5 pins and removes each one after 14 days, so the pinned bar stays current. It only ever unpins
  its own pins. Change these with `pin_categories`, `max_pins` and `pin_days` in `notice_bot/config.py`.
- Every **Sunday at 09:23** (Bangladesh time) a **weekly digest** lists the past 7 days' notices,
  grouped by category.

## How it works

1. Download the notice listing and parse out each notice (title, link, date).
2. Compare the links with `last_notices.json`, the list of notices already delivered.
3. For each new notice, oldest first, fetch its page for the full title, body and attached files, download the files, and send it to Telegram with the files attached.
4. Record each delivered notice in `last_notices.json`. The workflow commits that file back to a separate `state` branch, which is how the bot remembers state between runs without adding commits to `main`.
5. Pin it if its category is in `pin_categories`.
6. Unpin the bot's own pins that are over the limit or too old. The pinned message's ID is stored as `pinned` in that notice's entry until it is unpinned.

`last_notices.json` records each notice the bot has handled:

```json
{
  "url": "https://www.aiub.edu/adding-dropping-for-fall-2026-27",
  "title": "Adding Dropping for Fall 2026-27",
  "date": "27 Sep 2026",
  "seen_at": "2026-10-12 16:14:33"
}
```

`date` is the date shown on the notice board; `seen_at` is when the bot sent it, in Bangladesh time (UTC+6). Entries from
before this was added are bare `{"url": …}` objects (or plain URL strings, which are still read).

Behaviour worth knowing:

- **First run is silent.** If `last_notices.json` doesn't exist, the bot records what is on the board without sending anything, so you don't get dozens of old notices.
- **Failures are reported, once.** If the board can't be read, parses to zero notices (the site layout changed, or Cloudflare blocked the request) or a message can't be delivered, the run exits non-zero. After 3 failed runs in a row (about 2 hours) the workflow sends one "⚠️ … has failed" message to the chat, and one "✅ … working again" message when a run succeeds. A one-off failure stays quiet. A notice that failed to send is retried on the next runs, up to 5 attempts (`max_send_attempts`), then skipped so it can't fail every run. To change the threshold, edit `ALERT_AFTER` in `.github/workflows/schedule.yml`.
- **Files and pins are best effort.** A file that can't be downloaded is left out. If Telegram rejects the files, the notice is sent on its own. If the bot isn't allowed to pin, a warning is logged and the run carries on. The notice has already been delivered and recorded, so it is not sent twice.
- **Edited notices are re-sent.** If a notice already delivered now shows a different date or title on the board, it is sent again once, marked "🔄 Updated". Changes to the notice's body alone are not detected.
- **A notice page that won't load is postponed.** The notice waits for a later run instead of going out without its text and files; on its last attempt (`max_send_attempts`) it is sent as is.
- **A corrupt state file stops the run** instead of being treated as empty, which would resend everything.
- **A board it has never seen is not sent.** If none of the notices on the board are in `last_notices.json`, the site has most likely changed its links, and sending would repeat the whole board in the chat. The bot sends nothing and fails the run (so the alert above fires after 3 runs). Check the board, then run **Notice Scraper** from the Actions tab with **resync** ticked, or `python -m notice_bot --resync` locally. That records the board as sent without sending anything, and keeps existing pins.
- **State is never silently lost.** If the `state` branch changed during a run, the workflow rebases its state commit onto it before pushing, and retries. If the push still fails, the run fails.
- **Long titles are restored.** The listing truncates titles with "…", so the bot uses the full title from the notice page. A title too long for a Telegram message is shortened instead of blocking the notice.

## Setup

### 1. Create the Telegram bot

1. Message [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token.
2. Send any message to your new bot (or add it to a group or channel). In a group or channel, make the bot an admin with permission to **pin messages**, or pinning is skipped.
3. Find your chat ID by opening `https://api.telegram.org/bot<TOKEN>/getUpdates` and reading `message.chat.id`.

### 2. Deploy on GitHub Actions

1. Fork or clone this repository.
2. Under **Settings → Secrets and variables → Actions**, add:

   | Secret               | Value                       |
   | -------------------- | --------------------------- |
   | `TELEGRAM_BOT_TOKEN` | the token from BotFather    |
   | `TELEGRAM_CHAT_ID`   | the chat ID from step 1.3   |

3. Under **Settings → Actions → General → Workflow permissions**, choose *Read and write permissions* so the workflow can commit the state file to the `state` branch.
4. Create the `state` branch, which holds only `last_notices.json`:

   ```bash
   git worktree add --orphan -b state ../notice-state && cd ../notice-state
   git commit --allow-empty -m "chore: start notice state" && git push -u origin state
   ```

   With no `last_notices.json` the first run records the current board silently. Then trigger **Notice Scraper** from the Actions tab, or wait for the next run (every 45 minutes). **Weekly Digest** can be triggered the same way to try it out.

## Local development

Requires Python 3.11 or newer.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

pytest                       # run the tests
ruff check . && ruff format --check . && mypy

python -m notice_bot --dry-run              # print what would be sent; sends nothing, changes nothing
python -m notice_bot --dry-run --state-file empty.json   # with `[]` in empty.json: preview every notice on the board
python -m notice_bot --digest --dry-run     # preview the weekly digest
python -m notice_bot --resync               # record the board as sent without sending (no Telegram needed)
```

To send for real from your machine, export `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` and run
`python -m notice_bot`. Use `-v` for debug logging.

## Project layout

```
notice_bot/
  cli.py        argument parsing and wiring
  app.py        one check cycle: fetch → diff → send → record
  parser.py     HTML → data (pure functions, no network)
  http.py       Cloudflare-aware session with retries
  telegram.py   message layout and the Telegram API client
  digest.py     the weekly digest message
  categories.py title → category tag (emoji + label)
  state.py      the "already sent" store (atomic JSON file)
  config.py     settings
tests/          pytest suite, with HTML fixtures modelled on the real pages
.github/workflows/
  schedule.yml  45-minute run + state commit + failure/recovery alert
  digest.yml    weekly digest, Sunday morning
  ci.yml        lint, format check and tests on every push and PR
```

## Troubleshooting

| Symptom | Likely cause |
| ------- | ------------ |
| "No notices found … page structure may have changed" | aiub.edu changed its markup. Update `parse_notice_list` in `notice_bot/parser.py` and add a fixture. |
| Repeated fetch failures in Actions | Cloudflare is challenging the runner's IP. Re-running usually helps; otherwise see `notice_bot/http.py`. |
| "Telegram rejected the sendMessage: chat not found" | Wrong `TELEGRAM_CHAT_ID`, or you haven't messaged the bot yet. |
| The workflow can't push the state file | Enable read and write workflow permissions (setup step 2.3). |
| "Could not pin …: not enough rights" in the log | Make the bot a group/channel admin allowed to pin messages. |
