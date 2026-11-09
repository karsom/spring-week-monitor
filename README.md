# Spring-week monitor

Watches **Trackr** (JSON API) and **SimplyTK** (HTML tracker) and sends one push to your
phone via **ntfy** the first time any live spring week appears on either. If both sites
list the same opening you only get one alert. Personal use, light polling only.

## Privacy: everything stays private

- **GitHub repo: PRIVATE.** Create it as private and never switch it to public.
- **Your ntfy topic is never in the code.** It lives in a GitHub Secret (`NTFY_TOPIC`) or an
  environment variable on your own machine. Use a long random topic; anyone who knows the
  name can read it.
- The repo holds only the scripts and `state.json` (a list of opening names). No personal data.
- Nothing is published anywhere; the only outbound traffic is to Trackr, SimplyTK and ntfy.

## Two ways to run it

| | Setup A: GitHub Actions | Setup B: always-on machine |
|---|---|---|
| Cost | Free | Free (a Pi you own) or a few pounds/month (VPS) |
| Check frequency | ~every 30 min (private-repo free-minutes limit) | Every 5 min or faster (60 s minimum) |
| Timing reliability | Best-effort, often late | Reliable |
| Meets a ~10-minute target? | **No** | **Yes** (the source's own lag still applies) |

Run **one or the other, not both**, or you'll get duplicate pushes.

## Setup A: GitHub Actions (private repo)

1. **ntfy app:** subscribe to your secret topic.
2. **Create a PRIVATE GitHub repo.** Why 30 minutes: private repos get a limited monthly pool of
   free Actions minutes (2,000 on the free plan at time of writing; check yours) and every run
   bills a full minute. Twice an hour is about 1,500 min/month; every 5 minutes would be about 8,600.
3. **Upload these files**, keeping the folder layout. The workflow must be at
   `.github/workflows/monitor.yml`. If drag-and-drop skips the hidden `.github` folder, use
   *Add file -> Create new file*, type `.github/workflows/monitor.yml` as the name, and paste it in.
   Terminal alternative: `git init && git add . && git commit -m init && gh repo create spring-week-monitor --private --source=. --push`
4. **Add the secret:** Settings -> Secrets and variables -> Actions -> *New repository secret*:
   name `NTFY_TOPIC`, value = your topic.
5. **Test the push:** Actions tab -> *Spring week monitor* -> *Run workflow* -> tick
   `test_notify` -> Run. Your phone should buzz.
6. **Start it:** run the workflow once more with the box unticked. The first run silently
   records everything currently open and sends "Monitor is live". After that, each new opening
   is one push. (Enable the workflow if GitHub shows it as disabled.)

**Real 30-minute cadence:** GitHub's own cron is best-effort and in practice fires only every few
hours. The reliable trigger is an external cron (cron-job.org) calling the `workflow_dispatch`
API every 30 minutes with a GitHub token. `watchdog.yml` pushes a "Monitor stalled" alert if no
run has started for 2 hours (e.g. that token expired). Test it: Actions -> *Monitor watchdog* ->
Run workflow with `max_age_minutes` = 0.

## Setup B: always-on machine (needed for a reliable ~10-minute target)

A Raspberry Pi, an old laptop left on, or a small VPS. Nothing needs to be on GitHub at all.

```bash
pip install -r requirements.txt
export NTFY_TOPIC="your-secret-topic"
python monitor.py --test-notify          # check your phone buzzes
nohup python monitor.py --loop 300 &     # check every 5 minutes (60 s minimum)
```

For restarts after a reboot, wrap that command in a systemd service or an `@reboot` cron entry.
If you previously set up Option A, disable that workflow (Actions tab -> the workflow -> `...` -> Disable).

## Commands

| Command | What it does |
|---|---|
| `python monitor.py` | One check (what Actions runs) |
| `python monitor.py --loop 300` | Check forever every 300 s |
| `python monitor.py --test-notify` | Send a test push |
| `python monitor.py --dry-run` | Print alerts instead of sending (state is still saved; use `--state /tmp/x.json` to keep real state clean) |
| `python monitor.py --report` | Which source spotted openings first, and by how long |

## Settings (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `NTFY_TOPIC` | required | Your secret topic |
| `SIMPLYTK_URL` | `…/internship-tracker?programme=spring_week` | All UK spring weeks, every sector and year group. Your original page used `degree=first_year`, which hid Evercore, Rothschild and Standard Chartered, so it's not the default. To restore it, set this to your exact original URL. |
| `SIMPLYTK_MAX_PAGES` | 5 | Pages read per check (25 rows each). The spring-week list is 3 pages today; reading stops at the first empty page, so 5 covers the whole list. |
| `SIMPLYTK_TAGS` | `Spring week` | Which SimplyTK types count; empty string = everything |
| `EXCLUDE_REGEX` | none | Skip openings whose title matches, e.g. `women|black heritage` |
| `FAIL_ALERT_AFTER` | 3 | Failed checks in a row before a "monitor broken" push |

## How it behaves

- **Open** on Trackr = opening date reached (or a live link with no date) and not past its closing date.
- **De-duplication** is by normalised company + programme name across both sources, so a
  re-listing or a flapping feed won't re-alert. Alerts that fail to send are retried next run.
- **First run per source is silent**, so you don't get 30 pushes for things already open.
- **If a site changes layout or goes down,** you get one "Monitor problem" push after 3 failed
  checks, and a "recovered" push when it's back.
- **`state.json`** is the memory. On Actions it's committed back to the repo only when it changes.

## Limits (be realistic)

- Your delay = how long the *source* takes to notice an opening + your polling interval.
  Trackr is updated by people. SimplyTK says it checks firms' own career sites every few
  minutes, but that's its claim; run `--report` after a couple of weeks to see who is actually first.
- Scraping can break when a site changes. Check both sites' terms; keep this at personal, low-frequency use.
