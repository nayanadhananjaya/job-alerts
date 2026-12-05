# Job alerts → Telegram

Every hour from 7 AM to 12 midnight IST, a GitHub Action checks the careers pages of the companies in `config/companies.yaml`,
finds **new** QA / test / SDET jobs in Bengaluru, has Groq score each one against `profile/candidate.md`,
and sends the good ones to Telegram.

```
GitHub Actions (hourly, 7 AM–12 AM IST)
  └─ python -m jobalerts
       1. fetch jobs   Greenhouse · Lever · Ashby · SmartRecruiters · Workday · Oracle Cloud
       2. diff         against state/seen.json → only jobs not seen before
       3. filter       title keywords + India location (config/settings.yaml)
       4. score        Groq (openai/gpt-oss-120b), 5 jobs per call → score 0-100 + pay estimate
       5. alert        Bengaluru jobs with score ≥ threshold
       6. commit       state/ back to the repo (dedup memory + state/last_run.md report)
```

## One-time setup

Add three secrets under **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Where it comes from |
|---|---|
| `TELEGRAM_BOT_TOKEN` | @BotFather → your bot's token |
| `TELEGRAM_CHAT_ID` | @userinfobot → your numeric Id |
| `GROQ_API_KEY` | console.groq.com → API Keys (starts with `gsk_`) |

Then **Actions → Job alerts → Run workflow**, tick "Also send a Telegram test message", and run it.
You should get a ✅ message in Telegram within a couple of minutes.

## What to expect

- **First run per company:** only jobs posted in the last 3 days are alerted; older ones are recorded silently.
  This also applies to any company you add later.
- **After that:** one Telegram message per run, only when there's something new and good.
- **Progress / problems:** open `state/last_run.md`. It lists every company with its status:
  - `ok`: being watched
  - `seeded`: first look done
  - `not found`: no public board detected; add a Workday/Oracle URL
  - `error`: shows the reason

## Day-to-day changes (edit the file on GitHub, commit, and it runs straight away)

| Want to… | Edit |
|---|---|
| Add / remove companies | `config/companies.yaml` |
| More or fewer alerts | `match_threshold` in `config/settings.yaml` (lower = more) |
| Also watch other cities | add them under `locations.india` in `config/settings.yaml` |
| Change roles / exclusions / cities | `roles` and `locations` in `config/settings.yaml` |
| Update what Groq knows about you | `profile/candidate.md` |

## Adding a company that wasn't auto-detected

Open the company's careers site, click any job, and look at the address bar:

- **`myworkdayjobs.com`** → copy up to the site name, then add it like this:
  `https://walmart.wd5.myworkdayjobs.com/en-US/WalmartExternal/job/...` → `workday: https://walmart.wd5.myworkdayjobs.com/WalmartExternal`
- **`oraclecloud.com/hcmUI/CandidateExperience`** → copy up to and including `/sites/<something>`:
  `oracle: https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001`
- **`greenhouse.io/<slug>`**, **`jobs.lever.co/<slug>`**, **`jobs.ashbyhq.com/<slug>`** → `greenhouse: <slug>` / `lever: <slug>` / `ashby: <slug>`
- **SuccessFactors, Taleo, Eightfold, Darwinbox or a custom site** → not supported. Follow that company on LinkedIn instead.

You don't need to set any filters on the careers site; the script applies yours.

## Limits & costs

- **Groq free tier** (gpt-oss-120b): about 200K tokens/day. Each run scores at most 40 jobs, and the rest wait in
  `state/pending.json`. If the 120b quota runs out, it falls back to gpt-oss-20b.
- **GitHub Actions**: free and unlimited for public repos.
  To change the hours, edit the `cron` line in `.github/workflows/job-alerts.yml` (it is in UTC: IST minus 5:30).
- GitHub's scheduled runs can start a few minutes late at busy times.

## Run locally

```bash
pip install -r requirements.txt
export GROQ_API_KEY=... TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...
PYTHONPATH=src python -m jobalerts
```
