# Indian Stock Market News & Live Market Intelligence System

> **Start here:** [`docs/SYSTEM_GUIDE.md`](docs/SYSTEM_GUIDE.md) explains the
> whole system - where everything lives, how it runs on the server and how to
> rebuild it. [`docs/COMMANDS.txt`](docs/COMMANDS.txt) has every command
> (set up, start, stop, update, erase, move, back up). The specification it
> was built from is [`docs/original-spec.md`](docs/original-spec.md).

A local, **₹0-first** Indian stock-market intelligence system in Python. It collects
news and official NSE/BSE filings, groups them into events, watches for unusual
intraday moves, investigates why a stock is moving, and produces a pre-market
report for the exact overnight window — all on your own machine, with no paid API
required for normal operation.

> **Build status: all 10 phases complete.**
> Phases 1-9 delivered the foundation, news collection, the official record,
> the ISIN-keyed entity layer, the pre-market report, the market engine, the
> "why is this stock moving?" investigation engine, the full dashboard and
> historical analytics ([History](#16-historical-analytics)). Phase 10 adds
> **optional local AI** through Ollama - **off by default**, and the system
> runs entirely without it. Switched on, it helps only with the cases the
> deterministic pipeline could not settle, and every answer is checked by
> deterministic guards before anything changes. See
> [Optional local AI](#17-optional-local-ai).
>
> **There are no live prices until you supply a broker token.** Every free
> quote API that was checked refuses automated access, so live data comes from
> the API your own trading account gives you — see
> [Broker API setup](#13-broker-api-setup-and-daily-token-refresh). Until then
> the system uses NSE's published end-of-day file, and every quote from it is
> labelled **DELAYED** rather than dressed up as live.
> **History is only as long as the stored NSE price files.** On a fresh
> install that is a few weeks, and the History tab says so above every
> figure. Statistics refuse to show a number below `history.min_sample`
> observations and mark anything under `history.small_sample`.

---

## Table of contents

1. [Installation](#1-installation)
2. [Running](#2-running)
3. [Configuration](#3-configuration)
4. [Free data sources](#4-free-data-sources)
5. [Data limitations](#5-data-limitations)
6. [Source status](#6-source-status)
7. [Pre-market windows](#7-pre-market-windows)
8. [The 7% movement alert](#8-the-7-movement-alert)
9. [Rumour handling](#9-rumour-handling)
10. [Adding a news source](#10-adding-a-news-source)
11. [Adding a market-data provider](#11-adding-a-market-data-provider)
12. [Adding an exchange or company source](#12-adding-an-exchange-or-company-source)
13. [Broker API setup and daily token refresh](#13-broker-api-setup-and-daily-token-refresh)
14. [Managing the Hot Stocks watchlist](#14-managing-the-hot-stocks-watchlist)
15. [Window coverage and gaps](#15-window-coverage-and-gaps)
16. [Historical analytics](#16-historical-analytics)
17. [Optional local AI](#17-optional-local-ai)

Plus: [Running it on a server](#running-it-on-a-server) (24/7, opened with a link) ·
[without administrator rights](#running-it-without-administrator-rights) ·
[The collection pipeline](#the-collection-pipeline) ·
[Build phases](#build-phases) · [Project layout](#project-layout) ·
[Testing](#testing) · [Data-quality rules](#data-quality-rules)

---

## 1. Installation

Requires **Python 3.11 or newer** (developed and tested on 3.14).

```bash
git clone <your-repo>  # or just use this directory
cd News
python -m venv .venv
```

Activate the environment:

```bash
.venv\Scripts\activate
```

```bash
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

Copy the environment template. An empty `.env` is fine — the system runs
without any credentials, it just has no live prices and no push notifications.

```bash
copy .env.example .env
```

Create the database:

```bash
python run.py --init-db
```

### Verify the install

```bash
python run.py --check
```

This validates the configuration, the trading calendar and the source registry
without touching the network, and prints exactly which jobs are live and which
are still pending a later phase. **Read its calendar warnings** — see
[Pre-market windows](#7-pre-market-windows).

Then check the sources actually work. This one *does* use the network: it
fetches each feed once and reports what came back.

```bash
python run.py --check-sources
```

```text
SOURCE                           OK   HTTP   ITEMS   NEW    UNDATED  DETAIL
business_standard_companies      yes  200    35      35     0        3 filtered as off-topic
economic_times_markets           yes  200    50      50     0
financial_express_news_sitemap   yes  200    202     202    0        89 filtered as off-topic
moneycontrol_news_sitemap        yes  200    1000    1000   0        591 filtered as off-topic
...
11 of 11 sources working; 0 failed.
8 source(s) still have no adapter: nse_announcements, bse_announcements, ...
```

A working source is marked `verified` in the database; a failing one is
reported with its exact error rather than quietly assumed to work.

---

## 2. Running

```bash
python run.py
```

Then open <http://127.0.0.1:8000/>. Interactive API docs are at `/docs`.

That is the only command needed: FastAPI serves the dashboard directly, so there
is no separate frontend build step.

### Using the dashboard

- **Market** (the first tab): advancing vs declining stocks, top gainers and
  losers, the most traded stocks, unusual volume, a sector heat map and an
  equal-weight line of the NIFTY 50 members - all from NSE's end-of-day file,
  labelled as closing prices, never as a live feed. The equal-weight line is an
  average of the members' own closes, not the official index.
- **Any stock, anywhere:** click a symbol in any table, the ticker tape, a bar or
  a search result - or press **/** and type a name - to open its own view: a
  candlestick chart with volume and its confirmed news marked on the day it
  happened, its figures over the stored sessions, how it moved after each kind
  of news before, its corporate actions, and - kept apart, never on the chart -
  anything unconfirmed about it.
- **Search and filters on every tab:** type a stock, company or words from a
  headline, and pick filters such as Dividend, Bonus, Split, Buyback, Results,
  Orders, M&A or Fund raising, plus status and sentiment where they apply. On
  News, Corporate Actions, Business Events, Announcements and Rumours the search
  runs over everything stored, not just the rows on screen.
- **Global News:** world news that can move Indian markets, in four lists.
  *News* - world indexes, big global stocks, bonds, oil, gold, currencies and
  the economic data behind them. *Gov News* - government and central-bank
  action, foreign or Indian: tariffs, sanctions, trade deals, rate decisions,
  budgets, taxes, wars. *Trump* - his statements, speeches and actions, plus
  everything the White House publishes. *Rumours* - unconfirmed world items
  (unnamed sources, talks, plans being weighed), never shown in the other
  three. Pick how far back to look (up to 14 days), keep only items that name
  India, search, and click a headline for its summary and a link to the
  original; the same story from several outlets is one row with every link.
  Trump's own X and Truth Social posts cannot be collected - X needs a login or
  a paid API and Truth Social blocks automated readers, which is not worked
  around - so they appear when an outlet reports them. World items never enter
  the News Feed, the Pre-Market report or its coverage.
- **Full headlines and where they came from:** long headlines are shortened
  with … in the tables. Click one to see the full original headline from every
  source that carried it, when each published it, and a link to the original
  article or the exchange's filing.
- **Your own account:** everyone signs in with their own username (letters
  and numbers) and password - no email or phone number - and anyone with the
  link can create one from the sign-in page. Each person's **Hot Stocks list is
  private**: nobody else sees it, and each person's copy of the Pre-Market
  report pins their own stocks. Your name at the top right opens your account
  menu (Telegram alerts, change password, sign out). See [Accounts](#accounts) below.
- **Telegram alerts:** your name → **Telegram alerts** → **Connect** opens the
  bot in Telegram; press Start and you get a message within about a minute
  whenever news or a filing arrives for *your* Hot Stocks - official filings
  and news reports by default, unconfirmed items only if you turn them on (in
  their own message, marked not verified). Routine compliance filings are left
  out, and a report that is later confirmed is sent again as an update. In
  Telegram, `/stop` pauses and `/link` gives the current dashboard link.
  Uses the bot in `TELEGRAM_BOT_TOKEN`; settings under `telegram_alerts:` in
  `config.yaml`.
- **Help assistant:** double-click the brain logo at the top left (double-tap
  on a phone) and the chat opens from it. It answers questions
  about using the dashboard ("how do I find dividend news?", "why does
  Pre-Market say INCOMPLETE?"). It works out of the box from a built-in guide.
  For smarter answers, create a free Gemini key at
  <https://aistudio.google.com/app/apikey> and add `GEMINI_API_KEY=...` to
  `.env` - no restart needed. Only the question, the conversation and the open
  tab's name are sent to Google, never collected news or prices; it cannot see
  your data and does not give investment advice. Turn it off with
  `assistant.enabled: false` in `config.yaml`.
- **Dark / light:** the moon button. The choice is remembered on that device;
  with none made, the dashboard follows the system setting.
- Refreshing pauses while the page is in a background tab, only the open tab is
  fetched, and a panel whose data has not changed is not redrawn.

### All commands

| Command | What it does |
| --- | --- |
| `python run.py` | Dashboard + scheduler |
| `python run.py --collector` | Collection only, no dashboard (for an always-on device) |
| `python run.py --stop` | Stop the copy that is running (dashboard or collector) - see [Stopping it](#stopping-it) |
| `python run.py --remote` | Also open it to your phone / other PCs - see [Accessing it from your phone](#accessing-it-from-your-phone-or-another-pc) |
| `python run.py --set-password` | Set the master account's password (you sign in as `admin`) |
| `python run.py --init-db` | Create/migrate the database and exit |
| `python run.py --check` | Validate config, calendar and sources, then exit |
| `python run.py --check --json` | The same, machine-readable |
| `python run.py --list-jobs` | Show every configured job and its state |
| `python run.py --once <job>` | Run one job immediately and exit |
| `python run.py --check-sources` | Fetch every source once, report what works, mark the working ones verified |
| `python run.py --collect` | Run one collection pass over the current pre-market window and exit |
| `python run.py --source NAME` | Limit `--check-sources`/`--collect` to one source (repeatable) |
| `python run.py --port 9000` | Use a different port |
| `python run.py --log-level DEBUG` | Override the log level |
| `python run.py --config path.yaml` | Use an alternative config file |
| `python run.py --db path.db` | Use an alternative database file |

The database is checkpointed and closed cleanly on exit, so everything collected
is persisted before the machine goes off.

### Stopping it

Only one copy can run on a database at a time. Starting a second one prints
"Another copy of the system is already running" and starts nothing.

**In the window it runs in:** press **Ctrl+C**, or close the window.

**From anywhere else:**

```
python run.py --stop
```

It asks the running copy to shut down cleanly - the same as Ctrl+C - and
prints `Stopped cleanly.` within a second or two. If the copy has not stopped
after 30 seconds (it may be in the middle of a long job; change the wait with
`--stop-wait 60`), it is force-stopped - but only after checking that the
process really is `run.py`; anything else is left alone. A forced stop is safe:
the database survives it, and the next start's catch-up collects whatever was
missed. With `--db`, it stops the copy using that database.

#### Stopping it manually

If `--stop` cannot do it, these always can (Windows):

1. Find the process on the dashboard's port, in **Command Prompt**:
   `netstat -ano | findstr :8000 | findstr LISTENING` - the last number is its
   process ID.
2. Stop it and its child process: `taskkill /PID <number> /T /F`. Keep the
   `/T`: each run is two `python.exe` processes (the `.venv` launcher and the
   interpreter it starts), and `/T` ends both.
3. For a copy on another port, or to see every copy, in **PowerShell**:
   `Get-CimInstance Win32_Process -Filter "name='python.exe'" | Where-Object { $_.CommandLine -like '*run.py*' } | Select-Object ProcessId, CommandLine`
4. Or in Task Manager: **Details** tab, add the **Command line** column, find
   `python.exe` running `run.py`, right-click, **End process tree**.

### Accessing it from your phone or another PC

On this PC the dashboard never asks for a password, and you are the master
account. Every other device - a phone, another PC, anything through a tunnel -
must sign in: you as `admin`, everyone else with an account they create
themselves (see [Accounts](#accounts)).

**1. Set the master password** (once; typing is hidden, and only a salted hash
is stored, in `data/.dashboard_auth.json`):

```
python run.py --set-password
```

Setting it again signs every device of every account out. Until it is set,
nobody can sign in or create an account from another device.

**2. Start with remote access:**

```
python run.py --remote
```

(or set `app.remote_access: true` in `config/config.yaml`). The window prints
the address to use, for example:

```
Open the dashboard from your phone or another PC at:
  On this PC:          http://127.0.0.1:8000/
  From other devices:  http://192.168.0.105:8000/   (same Wi-Fi / network)
```

**3. Let Windows allow it.** The first time, Windows Defender Firewall asks
whether Python may accept connections: tick **Private networks** and click
**Allow**. If you missed that prompt, or a device still cannot connect:

- Settings > Network & internet > Wi-Fi > your network: set it to **Private
  network** (a Public network blocks devices from reaching this PC).
- Windows Security > Firewall & network protection > **Allow an app through
  firewall** > tick **Private** for Python, or, in a Command Prompt run as
  administrator:
  `netsh advfirewall firewall add rule name="Stock Intelligence dashboard" dir=in action=allow protocol=TCP localport=8000 profile=private`

**4. Open the address on your phone** (connected to the same Wi-Fi) and sign
in as `admin`. Your name at the top right has **Sign out**.

### Accounts

Everyone who opens the dashboard from another device signs in with their own
account. On the sign-in page, **Create an account** asks for just a username -
letters and numbers, 3-20 characters, unique whatever the case - and a
password (at least 8 characters). No email, no phone number.

- **Hot Stocks are private.** Each account has its own list. Nobody else sees
  it - the master account included - and the "watched" marks, the Hot Stocks
  history and the pinned block of the Pre-Market report and its Markdown are
  each person's own. (The report itself is built once for everybody, covering
  every watched stock; only whose stocks are pinned differs.)
- **The master account** is yours: username `admin` (change it with
  `accounts.master_username`), password from `run.py --set-password`. It has an
  **Accounts** tab: how many accounts there are, new today and this week, when
  each person joined and last signed in, and how many Hot Stocks each has -
  never which. The Hot Stocks list from before accounts existed became yours.
- **Forgotten passwords.** There is no email, so only you can help: in the
  Accounts tab, **Reset password**, type a new one and give it to them. Anyone
  can change their own password from their account menu. Either way, that
  person is signed out everywhere; nobody else is.
- **Block** keeps an account out (and signs it out) until you unblock it.
- **Limits** in `config.yaml` under `accounts:` - `allow_signup` (set `false` to
  stop new accounts), `max_users` (500), `signups_per_hour` from one
  connection (3) and `min_password_length` (8). Wrong passwords are limited
  per connection too, and a wrong username gets the same answer as a wrong
  password, so names cannot be guessed one by one.

**From anywhere - mobile data, another city.** Do not forward a port on your
router: that puts the dashboard on the public internet. Use
[Tailscale](https://tailscale.com) (free for personal use) instead:

1. Install Tailscale on this PC and on your phone, and sign in to the same
   account on both.
2. Start with `python run.py --remote`; the window now also lists a
   `100.x.y.z` address labelled *Tailscale*.
3. Open that address on your phone, from anywhere.

The connection is encrypted and only your own devices can reach it. If the
phone cannot connect over Tailscale, Windows may be treating the Tailscale
network as Public; in PowerShell run as administrator:
`Set-NetConnectionProfile -InterfaceAlias Tailscale -NetworkCategory Private`.

Things to know:

- **This PC must be on, awake and running `run.py`.** Set Windows not to sleep
  while plugged in if you want it reachable all day - or move it to a machine
  that stays on: [Running it on a server](#running-it-on-a-server).
- Over your home Wi-Fi the connection is plain HTTP. Do not sign in over a
  public Wi-Fi network except through Tailscale, which encrypts everything.
- Five wrong passwords in fifteen minutes from one address lock that address
  out for the rest of the fifteen minutes.
- A tunnel (Tailscale Funnel, Cloudflare Tunnel, ngrok) connects from this PC
  itself, but it can never skip the login: anything forwarded is treated as
  another device.

### Running it on a server

One copy, running day and night on a Windows Server, that you and a few
trusted people open with a link such as `https://stock-server.tail1a2b3c.ts.net`
- no domain needed. Code you change on your PC and push to GitHub reaches the
server within minutes, tested first.

```text
your PC  --git push-->  private GitHub repository  <--checks every 5 min--  server
phone / any PC  --https link-->  Tailscale Funnel  -->  127.0.0.1:8000 on the server
```

There is one database, on the server, so everyone sees the same thing:
anything changed on the website (the watchlist, a source switched off) is
saved there and everyone sees it.

**Why not Netlify** (or Vercel, GitHub Pages): they host websites and
short-lived functions. This system is a program that keeps running - the
scheduler collects news all night and the database lives on disk - so it needs
a machine that stays on.

#### What you need

- Windows Server 2019 or newer, always on, with internet access. No incoming
  port is opened: Tailscale connects outwards.
- Python 3.12 or newer from python.org. If the installer offers
  **Install for all users**, tick it.
- [Git for Windows](https://git-scm.com), with its default options (they put
  `git` on the system PATH, which the update task needs).
- Free accounts at [Tailscale](https://tailscale.com) and
  [GitHub](https://github.com).

#### 1. Put the code in a private GitHub repository (on your PC)

In the project folder:

```bash
git init -b main
```

```bash
git add .
```

```bash
git status
```

Check the list: `.env` (your API keys), `data\stock_intelligence.db` and
`data\.dashboard_auth.json` must **not** be in it - `.gitignore` keeps them
out. Then:

```bash
git commit -m "Stock intelligence system"
```

On github.com create a new **private** repository with nothing in it (no
README, no .gitignore), and push to it:

```bash
git remote add origin https://github.com/<you>/<repository>.git
```

```bash
git push -u origin main
```

#### 2. Give the server read-only access (on the server)

The server downloads from the private repository with a *deploy key*: it can
read this one repository and nothing else, and cannot push. In PowerShell
**as Administrator**:

```powershell
mkdir C:\ProgramData\StockIntelligence
ssh-keygen -t ed25519 -C "stock-intel-server" -f C:\ProgramData\StockIntelligence\deploy_key
```

Press Enter twice when it asks for a passphrase (the update task cannot type
one). If `ssh-keygen` is not found, use
`& "C:\Program Files\Git\usr\bin\ssh-keygen.exe"` instead. Then let only
administrators and the system read the key:

```powershell
icacls C:\ProgramData\StockIntelligence /inheritance:r /grant:r "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F"
```

On GitHub: your repository > **Settings > Deploy keys > Add deploy key**.
Paste what `Get-Content C:\ProgramData\StockIntelligence\deploy_key.pub`
prints, and leave **Allow write access** unticked.

#### 3. Copy the code, your data and your settings to the server

Still as Administrator on the server (one line; replace `<you>/<repository>`):

```powershell
git clone -c 'core.sshCommand=ssh -i C:/ProgramData/StockIntelligence/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=C:/ProgramData/StockIntelligence/known_hosts -o StrictHostKeyChecking=accept-new' git@github.com:<you>/<repository>.git C:\StockIntelligence
```

The key setting is saved in the clone, so the update task uses the same key.

Then bring over what is not in Git:

1. On your PC, stop the system: `python run.py --stop`.
2. Copy your PC's `data` folder over `C:\StockIntelligence\data` on the server
   (copy and paste through Remote Desktop works). This carries the database
   and everything collected so far.
3. Copy your `.env` (broker keys, Telegram, email) to `C:\StockIntelligence\.env`.
   Never put it in GitHub.

**From now on the server collects.** Do not leave the PC copy running as well:
the two would collect into two separate databases. To try changes on your PC
before pushing them, add `STOCK_INTEL__SCHEDULER__ENABLED=false` to the PC's
`.env`; it then shows the dashboard without collecting.

#### 4. Install the always-on service

```powershell
cd C:\StockIntelligence
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1
```

It creates `.venv`, adds the server's own settings to `.env` (listen only on
the server itself; everyone signs in, even on the server), upgrades the
database, runs the built-in check, and registers two scheduled tasks running
as SYSTEM:

| Task | What it does |
| --- | --- |
| `StockIntelligence` | Starts the dashboard and scheduler at boot |
| `StockIntelligence-Update` | Every 5 minutes: installs new code from GitHub (see below), and starts the dashboard again if it has stopped |

Options: `-Port 8000`, `-UpdateEveryMinutes 5`, `-Branch main`,
`-NoAutoUpdate`. Running it again is safe.

Then set the master account's password - you sign in as `admin`; everyone
else creates their own account (see [Accounts](#accounts)):

```powershell
.venv\Scripts\python.exe run.py --set-password
```

The link in the next step is on the public internet: use a long master
password (four or five random words), and keep it to yourself. Setting a new
one signs every account out. To keep one person out, block their account in
the Accounts tab; to stop new accounts, set `accounts.allow_signup: false`.

#### 5. Publish the link with Tailscale Funnel

1. Install Tailscale on the server ([tailscale.com/download](https://tailscale.com/download))
   and sign in.
2. In PowerShell as Administrator:

   ```powershell
   tailscale funnel --bg 8000
   ```

   The first time, it prints a link to switch Funnel on for your account;
   open it, approve, and run the command again. It then prints the address,
   `https://<server-name>.<your-tailnet>.ts.net/`.
3. Open that address on any phone or PC, anywhere, and sign in.

`--bg` keeps it on across restarts. `tailscale funnel status` shows it, and
`tailscale funnel --https=443 off` takes it down.

**More private alternative:** `tailscale serve --bg 8000` instead of `funnel`
gives the same kind of link, but only devices signed in to your Tailscale
network can open it. Each person then installs Tailscale and you invite them
to your network; strangers never even see the sign-in page.

#### Making changes

Change and test on your PC (`python -m pytest`), then:

```bash
git add -A
```

```bash
git commit -m "what changed"
```

```bash
git push
```

Within five minutes the server:

1. runs the full test suite on the new version in a separate folder - the
   running copy is untouched;
2. stops the dashboard and backs up the database to `data\backups` (the last
   three are kept);
3. switches to the new version, starts it, and waits for it to answer.

If the tests fail, it stays on the running version. If the new version does not
start within three minutes, it goes back to the previous one. Either way it
does not try that commit again: push a fix. Visitors notice only the restart,
usually well under a minute.

- **What happened:** `data\logs\update-last-check.txt` holds the latest check;
  `data\logs\deploy.log` lists every update, test failure and rollback.
- **Do not edit files on the server.** While any file from Git has been
  changed there, updates wait (it is logged); undo with `git checkout -- .`.
  Server-only settings belong in the server's `.env`, which is not in Git.
- `config.yaml`, `holidays.yaml` and `sources.yaml` are part of the code:
  change them on your PC and push.

#### Looking after it

In PowerShell as Administrator, in `C:\StockIntelligence`:

| To | Run |
| --- | --- |
| Restart it | `.venv\Scripts\python.exe run.py --stop` then `Start-ScheduledTask StockIntelligence` |
| Keep it stopped | `Disable-ScheduledTask StockIntelligence` then `.venv\Scripts\python.exe run.py --stop` (updates pause too) |
| Start it again | `Enable-ScheduledTask StockIntelligence` then `Start-ScheduledTask StockIntelligence` |
| Look for new code now | `Start-ScheduledTask StockIntelligence-Update` |
| Change your (master) password | `.venv\Scripts\python.exe run.py --set-password` |
| Remove the service | `powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall.ps1` (code and data stay) |

The dashboard's own log is `data\logs\stock_intelligence.log`. After a Windows
Update restart, the dashboard and the Funnel link come back by themselves.

### Running it without administrator rights

For a Windows computer you can log in to but are not an administrator on - a
server someone lets you use, for example (make sure they are happy for it to
be reachable from the internet). Everything runs under your own Windows
account:

- **The link** comes from Cloudflare's free *quick tunnel* - no account, no
  card: an address like `https://some-random-words.trycloudflare.com`. It
  **changes** whenever the tunnel restarts (after a server restart, or if the
  tunnel drops); the new link is sent to your Telegram and written to
  `data\logs\public-link.txt`. Cloudflare offers quick tunnels for testing,
  without an uptime promise.
- **The keeper** (`deploy\windows\user\keeper.ps1`) keeps the dashboard and the
  link running, starts either again if it stops, and every 5 minutes installs
  new code from GitHub with the same `update.ps1` as above - tested first,
  rolled back if it fails to start.
- **It stops when you sign out.** Close Remote Desktop with the **X** at the
  top - never **Sign out**. After the server restarts, log in once with Remote
  Desktop; the keeper starts from your Startup folder.

**1. Install Python and Git**, neither needs an administrator: Python 3.12 or
newer from python.org, and Git for Windows from git-scm.com (if it asks, choose
to install **only for you**). Open a new PowerShell window afterwards.

**2. A read-only key for GitHub.** In normal PowerShell:

```powershell
mkdir $HOME\.stock-intel
& (Join-Path (Split-Path (Split-Path (Get-Command git).Source)) "usr\bin\ssh-keygen.exe") -t ed25519 -C "stock-intel" -f "$HOME\.stock-intel\deploy_key"
```

Press Enter twice when it asks for a passphrase. Add the one line that
`Get-Content $HOME\.stock-intel\deploy_key.pub` prints as a deploy key on
GitHub (repository > **Settings > Deploy keys**, **Allow write access**
unticked).

**3. Download the code.** This uses GitHub's SSH over port 443, which works
even where port 22 is blocked (two lines; replace `<you>/<repository>`):

```powershell
$k = "$HOME\.stock-intel" -replace '\\', '/'
git clone -c "core.sshCommand=ssh -i $k/deploy_key -o IdentitiesOnly=yes -o HostName=ssh.github.com -p 443 -o UserKnownHostsFile=$k/known_hosts -o StrictHostKeyChecking=accept-new" git@github.com:<you>/<repository>.git $HOME\StockIntelligence
```

Then stop the copy on your PC (`python run.py --stop`) and copy its `data`
folder (and `.env`, if you have one) into `$HOME\StockIntelligence`.

**4. Telegram, so the new link reaches you** (optional, but without it the
link is only on the server):

1. In Telegram, open **@BotFather**, send `/newbot` and follow it. It gives
   you a *token*.
2. Open `$HOME\StockIntelligence\.env` in Notepad (create it if it is missing)
   and add `TELEGRAM_BOT_TOKEN=<the token>`. Keep the token to yourself.
3. Send your new bot any message. To share the link with others, add the bot
   to a group with them and send the message there instead: the link goes to
   the chat you last messaged the bot from.

**5. Set it up** (normal PowerShell):

```powershell
cd $HOME\StockIntelligence
powershell -ExecutionPolicy Bypass -File deploy\windows\user\setup.ps1
```

It installs the Python packages, adds this computer's settings to `.env`
(dashboard only on this computer; everyone signs in), checks the database,
downloads `cloudflared` from Cloudflare's GitHub releases, asks for the
sign-in password if none is set, finds your Telegram chat, puts the keeper in
your Startup folder, starts it and prints the link. Run it again at any time -
for example after adding Telegram.

| To | Run, in `$HOME\StockIntelligence` |
| --- | --- |
| See the current link | `Get-Content data\logs\public-link.txt` |
| See what the keeper did | `Get-Content data\logs\keeper.log -Tail 20` |
| See updates | `Get-Content data\logs\update-last-check.txt` and `data\logs\deploy.log` |
| Change your (master) password | `.venv\Scripts\python.exe run.py --set-password` |
| Restart everything | `powershell -ExecutionPolicy Bypass -File deploy\windows\user\setup.ps1` |
| Turn it off | `powershell -ExecutionPolicy Bypass -File deploy\windows\user\remove.ps1` (code and data stay) |

### Collector-only mode

Nothing is collected while your computer is off. If you want genuine overnight
coverage, run the collector on something that stays on — an old laptop, a
Raspberry Pi, a free-tier VM:

```bash
python run.py --collector
```

It runs only the jobs listed under `collector_mode.jobs` in `config.yaml` and
writes into the same database schema, leaving the heavy processing to your main
machine.

---

## 3. Configuration

Three files, all yours to edit. The code never rewrites them.

| File | Contents |
| --- | --- |
| `config/config.yaml` | Everything: market hours, pre-market window, movement thresholds, watchlist defaults, scheduler, alerts, dashboard |
| `config/holidays.yaml` | NSE/BSE trading holidays and special sessions — **verify this** |
| `config/sources.yaml` | Which sources exist, their tier and their backfill capability |
| `.env` | Credentials only. Never committed. |

Configuration is validated strictly: an unknown key is an **error**, not a
silently ignored typo, because a typo in a threshold would quietly change what
the system alerts on.

### Overriding from the environment

Any value can be overridden with `STOCK_INTEL__<SECTION>__<KEY>`:

```bash
STOCK_INTEL__APP__PORT=9000
STOCK_INTEL__LOGGING__LEVEL=DEBUG
STOCK_INTEL__MOVEMENT_ALERTS__DIRECTION=both
```

Precedence: model defaults → `config.yaml` → environment / `.env` → CLI flags.

### Things worth knowing

- **`collection.respect_robots_txt` cannot be turned off.** Setting it to false
  fails validation. The system does not bypass robots.txt, paywalls, logins,
  CAPTCHAs or anti-bot protections, and the config will not let you configure it
  to.
- **`local_ai.enabled` is `false` by default.** The core system works entirely
  without Ollama or any cloud LLM.
- **All times are IST.** `market.premarket.cutoff: "08:30"` means 08:30
  Asia/Kolkata, whatever your machine's timezone is.

---

## 4. Free data sources

| Kind | Source | Backfill | Cost |
| --- | --- | --- | --- |
| Official filings | NSE / BSE corporate announcement and corporate action archives | `date_range` | free |
| Security master | NSE equity list (~2,585) and NSE Emerge SME list (~572): symbol, name, series, ISIN, face value | `none` | free |
| Sector + index | NSE index constituent files (the only public files carrying an `Industry` column) | `none` | free |
| F&O universe | NSE market-lot file (~212 underlyings) | `none` | free |
| Regulatory | SEBI and RBI press releases | `date_range` | free |
| News (RSS) | Economic Times (x2), Business Standard (x2), Mint (x2), BusinessLine, Moneycontrol (x2) | `recent_items_only` | free |
| News (sitemap) | Financial Express, Moneycontrol news sitemaps | `sitemap` (~48h) | free |
| Global News (RSS) | CNBC (x4), BBC, Guardian, Economic Times (x2), Business Standard, Mint, BusinessLine (x2) | `recent_items_only` | free |
| Global official (RSS) | White House presidential actions and news, US Federal Reserve monetary policy and speeches | `recent_items_only` | free |
| Live prices | A broker API your own trading account gives you free access to | n/a | free with an account |
| Delayed prices | Polled fallback, labelled **DELAYED** in the dashboard | n/a | free |

Everything is accessed through published feeds, public category pages, sitemaps
and downloadable archives. Nothing requires a paid subscription.

All 11 news sources, every exchange and regulator feed, and all four
security-master files were verified live (last run 2026-09-25) and are marked
`verified: true` in `config/sources.yaml`. Exactly one entry is configured but
deliberately **not** verified: BSE's corporate-action page, which serves only
its single-page-app shell to a plain request. It shows as *not collecting*
rather than as healthy. BSE's scrip master is listed and disabled for the same
kind of reason - it needs a browser session, which is not bypassed.

The Global News feeds sit in their own `global:` group, marked
`relevance: global`: an item is kept for a world-market, economy, trade or
government signal rather than an Indian-equity one, and stored like any
article but never turned into an event. Which of the four lists it shows in is
decided when the tab is read (`backend/global_news/topics.py`), so a rule
change applies to everything already stored. All 16 were verified live on
2026-09-30. Two sources were tried and not used: PIB's RSS serves Hindi-only
items with no publication dates, and Truth Social answers 403 to automated
readers - it is listed, disabled, with that reason.

The security-master files sit in their own `reference:` group in
`config/sources.yaml`. They are not news feeds, so the collection pipeline does
not fetch them and never reports them as a source that collected nothing; the
security-master sync reads them on its own schedule, with the same robots.txt
checks, rate limits and fetch logging as any feed.

**What each exchange feed can and cannot do.** Only NSE's corporate
announcements API accepts `from_date` / `to_date`, which makes it the one
source that can report *complete* coverage of a pre-market window. BSE
publishes a flat `announcements.xml` with no date parameters, so it declares
`recent_items_only` and its coverage is reported as partial - claiming
otherwise would manufacture coverage it cannot deliver.

**NSE publishes its announcements twice**, as a JSON API and as an RSS file,
with a different identifier in each. The RSS feed is declared a `mirror_of`
the API in `config/sources.yaml`: a filing that matches one the API already
holds is merged into it, and one that does not is still stored, because the
RSS file runs ahead of the API's paged window. Without this the official
record counted 825 filings twice.

**Screener.in** has no public global news page - `/announcements/` needs a
login and `/news/` does not exist - so it is wired as a per-company source at
`credible_news` tier. Its value is the plain-English summary; its dates are
day-precision only, so it never reports complete window coverage and is never
treated as the primary record.

**A note on Financial Express.** Its `/feed/` URL serves an HTML category
page, not RSS, and the site advertises no RSS feed. Its **news sitemap**
(declared in its own `robots.txt`) is used instead, which is a better source
anyway: a sitemap carries roughly 48 hours of lookback where an RSS feed
carries only the latest items. Moneycontrol's news sitemap is used for the
same reason, alongside its RSS feeds.

### Rules that are not negotiable

- robots.txt, rate limits and terms of service are respected.
- CAPTCHA, paywalls, login restrictions and anti-bot protections are **never**
  bypassed. A source that cannot be read within those rules is marked
  unavailable and the pipeline continues without it.
- You are never asked for a password — not for a broker, not for NSE/BSE, not for
  email, not for any social account. Only API keys and session tokens you obtain
  yourself through the provider's own login.

---

## 5. Data limitations

Stated up front, because the system is built to show these rather than paper over
them:

**Nothing is collected while your computer is off.** On startup a catch-up job
asks every source for as much of the current pre-market window as it can serve.
Exchange archives can fill the whole window. Most RSS feeds cannot — they hold
only the latest items — so a Monday report will normally show a real gap for
Friday evening unless a collector was running. That gap is printed, never hidden.
See [Window coverage and gaps](#15-window-coverage-and-gaps).

**There is no free live quote feed, and this is why.** Every candidate was
checked against this project's own robots.txt-respecting fetcher:
`query1.finance.yahoo.com` and `stooq.com` both **disallow** it in robots.txt,
and `alphavantage.co` answers with an anti-bot interstitial. None of those is
bypassed. So live prices come from the API your own broker account gives you
(see [Broker API setup](#13-broker-api-setup-and-daily-token-refresh)).

**Without a broker token, prices are yesterday's close.** The fallback provider
is NSE's own published end-of-day file (`sec_bhavdata_full`), which is free,
official and robots-permitted, and carries the previous close, the day's range,
traded volume and delivery percentage for about 3,390 securities. It is
**labelled DELAYED on every row and in every API response**, and the dashboard
leads with a banner saying there are no live prices. It is genuinely useful -
it is what gives the scanner its previous close and its 20-day volume baseline -
but it is one price per day, so **intraday movement cannot be detected from
it**. A scan in that state reports that it cannot detect movement, which is
different from reporting that it found none.

**Triggers found in delayed data are stored but never notified.** A stock that
traded 4x its normal volume yesterday is a real observation and is recorded as
one; it is not announced as a live move, because it is not one.

**The broker adapter has not been verified against a live account.** There are
no broker credentials in this install, so its request shape, headers and field
mapping follow the published API documentation and are covered by tests against
recorded-shape payloads - but nobody has yet run it against a real token. It
reports itself unconfigured until you supply one, so nothing downstream
mistakes it for a working feed.

**Free market data is imperfect.** Expect delays, rate limits, incomplete BSE
coverage and limits on how many symbols can stream at once. Every quote records
its provider and whether it is delayed; symbols a provider cannot serve are
omitted and logged as missing rather than filled with a plausible number.

**Price bands limit what can trigger.** A stock in a 2%, 5% or 10% band cannot
reach +7% at all, so band-relative triggers matter more than absolute
percentages. The scanner loads each stock's band daily and skips or scales
thresholds that exceed it.

**Timestamps are only as precise as the source.** Each item records how precisely
its time is known (`exact`, `minute`, `hour`, `day`, `unknown`). An item known
only to a date renders as "Tuesday 12 Aug (time not published)", never as an
invented clock time. An item with no usable time is kept and flagged for review,
not silently dated.

**The holiday calendar can go stale.** Exchange circulars change and library
holiday lists lag them. `config/holidays.yaml` ships with **2025 unverified and
2026 deliberately incomplete** — you must reconcile it against the exchange
circular. The system warns loudly at startup and refuses to compute a window for
an unlisted year rather than assuming it is holiday-free.

**A sector is published for only some securities.** NSE states an `Industry`
only in its index constituent files, which cover roughly **750 of the 3,167**
securities in the master. The rest have `sector_id = NULL`, reported as "no
published sector" rather than bucketed into an invented "Other" - a made-up
bucket would look like real data. `config/sectors.yaml` is where you classify
them yourself, and it also holds the sector importance weights. NSE's deeper
three taxonomy levels (sector -> industry -> basic industry) are not published
for download at all, so those columns stay empty.

**Company names are matched exactly, never approximately.** This is a
deliberate choice, tested against the real data: a 95%-similarity fallback
would have recovered two genuine spelling variants (NSE writes "Chambal
Fertili**z**ers", BSE "Fertili**s**ers") while also merging "JM Financial
Services" into "KJMC Financial Services" - two unrelated companies. Resolving
to nothing is recoverable; resolving to the wrong company is not. So a BSE
filing whose company name does not match the NSE master exactly stays
unlinked and is counted.

**Roughly half of BSE filings cannot be linked to a security, and that is
correct.** Of the distinct unlinked company names, about two thirds are mutual
fund and ETF *units* (not equities at all), and most of the rest are BSE-only
listings with no row in NSE's equity list. BSE's own scrip master needs a
browser session, which is not bypassed, so BSE scrip codes are learnt from the
titles of BSE announcements instead - about 719 of them so far.

**Not every filing gets an event type.** Roughly two thirds of exchange
filings are procedural - trading-window closures, NAV declarations, newspaper
copies - and are deliberately left untyped. Where the exchange states a SEBI
LODR category ("Outcome of Board Meeting", "Credit Rating- Revision"), that
label is used, which is the exchange's own classification rather than a guess
from the subject line. BSE's `announcements.xml` carries no category at all,
so its filings depend on keyword matching alone.

**A clarification can only resolve a report the system collected.** SEBI
Regulation 30(11) rumour verifications and exchange price/volume queries are
detected and stored, but if the report being answered came from outside the
configured sources there is nothing to link to. Those are counted and
reported as `unlinked` rather than quietly dropped.

**`RUMOUR` and `DENIED` counts are currently zero, and that is honest.** No
unofficial sources are configured yet, so the weakest status anything reaches
is `REPORTED`. The rumour section exists, is kept strictly separate from
confirmed information, and says that it reflects news-tier reports only.

**About a third of a window's filings are compliance paperwork, and the report
says so.** Trading-window closures, AGM scrutinizer reports and newspaper-copy
filings are real, correctly recorded official filings - on a normal night 912
of 2,790 events - but they are not news, and left in they crowd out actual
order wins and litigation. The pre-market report sets them aside, **states how
many**, and they remain listed under Official Announcements and queryable
through `/api/events`. Nothing is deleted.

**The Daybook is selected by importance, then displayed by sentiment.** The
spec asks for Positive → Neutral → Negative ordering and a 25-50 stock target.
Applying the cap *after* sorting by sentiment produced a 50-line Daybook of 50
positives and no negatives at all, which misrepresents a window badly. So the
cap picks the most important stocks whatever their sentiment, and the sentiment
ordering is applied to what survives. When a window genuinely holds fewer than
the target, the Daybook prints what there is and says it was not padded.

**A parsed value is never printed beside a different stated one.** A long
article may mention several figures - an order note giving both a Rs 2,025
crore order and a Rs 13,219 crore order book - and the parser picks one. Where
the publisher's own text already quantifies itself, their figure stands alone;
the parsed value is only added when the text states none.

**An investigation never claims causation, by construction.** Its conclusions
come from a closed set of ten evidence-based phrasings; the strongest available
is "possible catalyst". A test scans every one of them for causal language
("caused", "due to", "driven by", and nine more) and fails if any appears. Where
the timing rules a story out, the report says so - "movement preceded the news
by 88 minutes" - because ruling something out is more useful than leaving it
ambiguous. Where several stocks in the sector or the market moved together,
that is reported instead of a company-specific story.

**Every source an investigation consults is recorded, including the empty
ones.** "Searched NSE, BSE, news and the regulators, found nothing" is a
different statement from "did not look", and only the recorded source list
distinguishes them.

**An exchange notice belongs to no company.** BSE's own notices - a listing of
someone else's debentures, an index change - were being attributed to BSE
Limited, because the headline's leading word is the exchange's name. That gave
one security 80 events with nothing to do with it. More generally, when an
official filing *states* a company that is not in the security master (a
BSE-only listing, an ETF unit), the item is now left unattached rather than
assigned to whichever company its body happens to mention.

**An event whose subject cannot be identified stays unattached.** About a
third of events have no `primary_security_id`: market-wide commentary that
names no company, and headlines naming two companies where neither is clearly
the subject. Those are counted and shown as "not identified" rather than
attached to a best guess, and a two-company headline records both as
*related* with no primary. Deduplication still groups by company name, so an
abbreviation like "KPIL" used alone in a headline remains a separate event
from the full name.

**Foreign-currency amounts are not ranked.** A "$450 mn contract" is stored
and displayed with its value, but `financial_value` stays empty because
converting it would need an FX rate the system refuses to invent. Only rupee
amounts feed importance ranking and value-based event matching.

**General news feeds carry a lot that is not market news.** Roughly half of
what arrives is filtered out (sport, entertainment, personal finance, crime).
Filtered items are kept with `is_relevant = 0` and the reason, so a filter
mistake can be found later rather than silently losing a real event. See
`/api/articles?relevant_only=false`.

---

## 6. Source status

Every fetch is recorded: fetch time, HTTP status, parse status, item count,
errors, and the last successful fetch. The dashboard's source panel shows:

```text
SOURCE STATUS

NSE:                 Available
BSE:                 Available
Business Standard:   Unavailable since 07:18 AM
Economic Times:      Available
```

The states are honest by design:

| State | Meaning |
| --- | --- |
| `available` | Fetched and parsed successfully, recently |
| `degraded` | Failing, but below the failure threshold |
| `unavailable` | Past the failure threshold, **or** no successful fetch within `collection.unavailable_after_minutes` |
| `unknown` | Configured but has never succeeded — never reported as available |
| `disabled` | Turned off in `sources.yaml` |

Failure counters survive a restart, so "unavailable since 07:18" does not reset
to a clean slate when you restart the process.

Per-source history: `GET /api/sources/<name>/fetches`.

---

## 7. Pre-market windows

The overnight window is:

```text
previous trading day 15:00 IST  ->  current trading day 08:30 IST
```

**On a Monday that resolves to Friday 15:00 → Monday 08:30**, which covers Friday
after-market news, Friday evening, Saturday, Sunday, overnight and Monday
morning. This is derived from the trading calendar, not from calendar-day
arithmetic — Monday is never implemented as "yesterday".

Holidays widen it automatically:

| Trading date | Window | Duration |
| --- | --- | --- |
| Tue 12 Aug 2025 | Mon 15:00 → Tue 08:30 | 17.5 h |
| Mon 11 Aug 2025 | **Fri** 15:00 → Mon 08:30 | 65.5 h |
| Mon 18 Aug 2025 (Fri 15 Aug was a holiday) | **Thu** 15:00 → Mon 08:30 | 89.5 h |
| Fri 3 Oct 2025 (Thu 2 Oct was a holiday) | **Wed** 15:00 → Fri 08:30 | 41.5 h |

Every report stores the exact window it used:

```text
PRE-MARKET WINDOW
Start: Friday 15:00 IST (08 Aug 2025)
End: Monday 08:30 IST (11 Aug 2025)
Non-trading days covered: Sat 09 Aug (weekend), Sun 10 Aug (weekend)
```

Check any date: `GET /api/calendar/premarket-window?date=2025-08-11`, or use the
date picker in the dashboard's System panel.

### You must verify the holiday calendar

`config/holidays.yaml` drives all of this, and a wrong entry silently produces a
report for the wrong period. It ships marked unverified:

1. Open the exchange circular:
   - NSE: <https://www.nseindia.com/resources/exchange-communication-holidays>
   - BSE: <https://www.bseindia.com/static/markets/marketinfo/listholi.aspx>
2. Copy the **equity segment** trading holidays into the `years:` block.
   (Clearing and settlement holidays do not affect the trading calendar — do not
   add them.)
3. Add any Muhurat or special live session under `special_sessions:` with its own
   open/close times.
4. Set `verified: true` and `complete: true` for that year, and update
   `meta.last_verified`.

`python run.py --check` tells you exactly what is missing. Weekends are handled
by the `weekend_days` rule and need no entries.

**2026** is complete and verified: all 15 weekday holidays come from NSE
circular [NSE/FAOP/71777](https://nsearchives.nseindia.com/content/circulars/FAOP71777.pdf)
(12 Dec 2025). The Diwali Muhurat session on Sunday 8 Nov 2026 is not in the
file yet - NSE has not published its timings - so add it under
`special_sessions:` when that circular is out.

**2027** is incomplete: NSE had not published its 2027 list by late September
2026 (it usually does in December). Only Republic Day, the one fixed-date
national holiday on a 2027 weekday, is listed; replace the block from the
circular when it appears. `python run.py --check` keeps warning until then.

The history layer does not trust the calendar blindly either way: when the
calendar names a day that has no NSE file and the next file's `PREV_CLOSE`
continues seamlessly from the previous one, it treats that day as a holiday
and says so in the reaction's note.

Special sessions are modelled properly: a Muhurat day is a trading day with its
own hours, and because it can close before 15:00, the window then starts at that
session's close so the gap is not missed
(`premarket.special_session_start_at_close`).

---

## 8. The 7% movement alert

> **Paused for now.** Movement alerts need live prices, and live prices need
> a broker API (see [13. Broker API setup](#13-broker-api-setup-and-daily-token-refresh)).
> Until one is set up, the `movement_scan` job is off and the **Live Market**,
> **Stock Movers** and **Why Is This Stock Moving?** tabs are hidden
> (`dashboard.paused_sections` in `config.yaml`). NSE's end-of-day file still
> gives the day's top gainers and losers on the Market tab. To bring them back:
> set up the broker, set `movement_scan` to `enabled: true` and empty
> `paused_sections`.

The headline trigger is **a stock that starts moving and reaches roughly +7%
within 1–2 hours**, plus earlier acceleration signals:

```yaml
movement_alerts:
  reference: rolling_low   # rolling_low | day_open | prev_close
  direction: up            # up | down | both
  windows:
    - minutes: 30
      price_change_pct: 3
    - minutes: 60
      price_change_pct: 5
    - minutes: 120
      price_change_pct: 7
  volume_multiplier:
    enabled: true
    threshold: 3.0
```

**Reference point.** The default `rolling_low` measures from the lowest traded
price in the trailing window, which is what "a stock that starts moving" means.
Every alert *also* records the change from the previous close and from the day's
open, because a stock that gapped up 5% and drifted to +7% is a different event
from one that climbed 7% off an intraday low.

**Price bands and circuits.** Each stock's band is loaded daily. An upper-circuit
hit — or coming within `near_circuit_distance_pct` of it — is its own trigger,
and a percentage threshold larger than the stock's own band is skipped rather
than waited on. Stocks with no fixed band (typically F&O names) use the normal
thresholds.

**Downside moves** use the same window logic (−7% in 120 minutes, lower-circuit
hits) via `direction`.

**Scan universe.** Configurable (`NIFTY500` + F&O by default) because live feeds
cap concurrent symbols. **Every Hot Stocks watchlist stock is always included**,
whatever the universe or the cap; other symbols are trimmed first and the
dashboard reports which ones are not covered.

When an alert fires, the "Why is this stock moving?" engine investigates
automatically and compares the movement timing against news and filing timing —
using evidence-based wording ("possible catalyst", "movement preceded the
announcement by 88 minutes", "no obvious news catalyst found"), never a causal
claim.

---

## 9. Rumour handling

Unofficial information is collected, because it moves stocks — but it is labelled
and kept in its own dashboard section. It is never mixed with confirmed news.

| Status | Means |
| --- | --- |
| `CONFIRMED` | Official NSE/BSE filing, official company announcement, or authoritative primary source |
| `REPORTED` | One or more credible, established news organisations report it; no official confirmation yet |
| `UNCONFIRMED` | A specific claim from an identifiable but less-established source |
| `RUMOUR` | Anonymous or social speculation, forwarded messages, weak or unverifiable claims |
| `DENIED` | The company or exchange has officially denied it |

The first four run strongest to weakest. `DENIED` is a resolution, not a rank.

**More credible outlets raise importance but never turn REPORTED into
CONFIRMED.** Only an official source does that.

**Status history is append-only.** As evidence arrives (RUMOUR → REPORTED →
CONFIRMED, or REPORTED → DENIED) every change is stored with its own timestamp
and the source that caused it. Earlier statuses are never overwritten.

**Exchange clarification requests and company replies** are tracked as their own
official events and linked to the original report — the usual way a REPORTED item
gets resolved. A denial stays linked to the report it denies.

Separately from status, every event is tagged `Positive`, `Neutral` or
`Negative` for the company concerned, assigned deterministically from event type
and direction first (order win = Positive, order loss = Negative, rating
downgrade = Negative, routine board-meeting notice = Neutral). Sentiment
describes the news; it is not a price prediction.

RUMOUR items are excluded from the India Daybook by default; any Daybook line
that is not CONFIRMED carries its status, e.g. `(Positive) [REPORTED]`.

---

## The collection pipeline

```text
fetch -> parse -> normalize -> classify -> filter -> store -> cluster -> coverage
```

Every stage is fault-isolated. One broken feed produces a failed source
report and the run continues; one malformed record inside a good feed is
reported without discarding the rest of it.

What each stage guarantees:

| Stage | Guarantee |
| --- | --- |
| **normalize** | The original headline is stored exactly as published. A display headline may be shortened; it never overwrites the original. Timestamps are kept as the source gave them, with a recorded precision (`exact`, `minute`, `hour`, `day`, `unknown`). |
| **classify** | Deterministic keyword matching against the event-type catalogue in the `categories` table, which you can edit. Sentiment comes from the event type and its direction, never a guess. |
| **filter** | An off-topic item is stored with `is_relevant = 0` and a reason. Nothing is deleted. |
| **store** | Articles are never merged and never deleted. A re-fetch updates the row; a known timestamp is never overwritten with `NULL`. |
| **cluster** | Articles are grouped into events with every source retained. |
| **coverage** | What each source genuinely covered, gaps included. |

### Timestamps

The single rule is that no timestamp is ever invented. An item whose
publication time cannot be parsed is stored with `published_at = NULL`,
counted in the run report, queued for review and **excluded from every
window** - it is not dated by when the system happened to see it. See
`/api/articles/undated`.

When a feed gives no time at all and `collection.enrich_missing_timestamps`
is on, the article page is fetched once and its structured metadata
(JSON-LD `datePublished`, then `article:published_time`, then `<time
datetime>`, then a visible byline) is read. The number of such extra requests
is capped per run.

### Deduplication

Text similarity alone merges unrelated stories, so a match needs agreement
across independent signals:

- **subject company** - decisive. Two companies winning orders from the same
  customer share an entity name but are not the same event.
- **financial values** - decisive. Two different order values are two
  different orders. Compared as *sets*, so a headline quoting both an order
  value and a cumulative total still matches one quoting only the order.
- **time proximity** - 36 hours by default, tightened to 6 for macro and
  index copy, which recurs almost verbatim every session.
- **event type** and **text similarity** - weighted.

A signal that is *absent* never counts against a match; only a conflicting
one does. When value, event type and company all agree independently, that
outweighs middling text similarity.

The similarity backend degrades rather than failing: sentence-transformers if
installed, else TF-IDF character n-grams, else rapidfuzz. `python run.py
--check` and the startup log both name the one in use.

### Things the pipeline will not decide for you

Ambiguities are surfaced in `review_queue` rather than guessed at
(`/api/review-queue`):

| Kind | Meaning |
| --- | --- |
| `missing_timestamp` | No publication time could be parsed |
| `possible_duplicate` | Scored just below the clustering threshold |
| `ambiguous_category` | Two event types scored within 15% of each other |

---

## 10. Adding a news source

**1. Add it to `config/sources.yaml`:**

```yaml
news:
  - name: my_source_markets
    adapter: rss
    tier: credible_news          # -> REPORTED
    backfill: recent_items_only
    url: "https://example.com/markets/feed"
    enabled: true
    verified: false
    rate_limit_seconds: 2.0
```

`tier` drives the confirmation status, and `backfill` drives honest coverage
reporting — so declare it accurately:

| `backfill` | Meaning |
| --- | --- |
| `date_range` | Any past window can be queried |
| `recent_items_only` | Only the latest items are available (most RSS) |
| `sitemap` | Limited lookback via a news sitemap |
| `none` | No historical access |

If the source uses the existing `rss` adapter (Phase 2), that is all you need.

**2. For a new adapter**, subclass `NewsSource` in `backend/sources/news/`:

```python
from backend.models.enums import BackfillCapability, SourceTier
from backend.sources.base import NewsSource, RawItem
from backend.utils.timeutils import TimeWindow

class MySource(NewsSource):
    source_group = "news"
    tier = SourceTier.CREDIBLE_NEWS
    backfill_capability = BackfillCapability.RECENT_ITEMS_ONLY

    async def fetch(self, window: TimeWindow | None = None):
        ...   # return the raw payload

    def parse(self, response) -> list:
        ...   # split it into source-shaped records

    def normalize(self, item) -> RawItem | None:
        ...   # return a RawItem, or None to drop a non-article
```

Then register it:

```python
from backend.sources.registry import get_registry
get_registry().register_adapter("my_adapter", MySource)
```

You never call `fetch`/`parse`/`normalize` yourself — `collect()` orchestrates
them, catches every failure into `FetchResult.errors`, and keeps the pipeline
running. Rules for `normalize`: preserve the original headline and URL exactly,
preserve the source's own timestamp, and leave an unknown time as `None` rather
than substituting the detection time.

---

## 11. Adding a market-data provider

Implement `MarketDataProvider` in `backend/market_data/providers/`:

```python
class MarketDataProvider:
    def is_configured(self) -> bool: ...
    @property
    def capabilities(self) -> ProviderCapabilities: ...
    async def get_quotes(self, symbols) -> dict[str, Quote]: ...
    async def get_quote(self, symbol) -> Quote | None: ...
    async def get_intraday(self, symbol, start, end, *, interval_seconds=60): ...
    async def get_volume(self, symbol) -> int | None: ...
    async def get_price_bands(self, symbols) -> dict[str, float]: ...
```

Then add its name to `market_data.provider_priority` in `config.yaml`. The first
provider that reports itself configured and healthy wins.

Two things the interface requires:

- **Declare your limitations** in `ProviderCapabilities`: `delay_seconds`,
  `max_streaming_symbols`, `covers_bse`, and free-text `limitations`. A delayed
  feed is labelled DELAYED everywhere it appears.
- **Omit what you cannot serve.** `get_quotes` returns only the symbols it
  actually has; the caller logs the rest as missing market data. Never return an
  invented value.

`prioritise(symbols, must_include)` trims a symbol list to your cap while keeping
the watchlist — pass the Hot Stocks list as `must_include` and it is never
dropped to fit a limit.

---

## 12. Adding an exchange or company source

Same `NewsSource` interface, with `tier: official_exchange`,
`official_company` or `official_regulator` — which makes items `CONFIRMED`.

Specific to official sources:

- Set **both** `exchange_received_at` (when the exchange received the filing) and
  `exchange_disseminated_at` (when it published it). Price comparisons use the
  dissemination time; a move that began between receipt and dissemination is
  worth flagging.
- Prefer officially published feeds and downloadable archives. If an official
  endpoint cannot be reached without bypassing a protection, raise
  `SourceUnavailable` — the source is marked unavailable and the pipeline
  continues. Do not work around it.
- Declare `backfill: date_range` only if the endpoint genuinely accepts a date
  range, since that is what lets the report claim complete coverage.

For company investor-relations pages, add entries under `company:` in
`sources.yaml`. An empty list is normal — exchange filings already cover company
announcements.

---

## 13. Broker API setup and daily token refresh

> **Dhan is built in.** With a Dhan Data API plan, put `DHAN_CLIENT_ID` and a
> 24-hour `DHAN_ACCESS_TOKEN` (web.dhan.co → My Profile → Access DhanHQ APIs →
> Generate Access Token; no API key or redirect URL needed) in `.env`. The
> system then has live prices, the live option chain, and the live-price tabs.
> `python run.py --dhan-check` confirms it works; `python run.py --dhan-history`
> downloads index candles and past option prices into `data/market_history.db`
> for the Simulator. Only market-data endpoints are ever called - holdings,
> positions, orders, funds, the profile and Dhan watchlists are refused in the
> code. The generic broker notes below are for other brokers.

Public exchange websites are not sanctioned live-data feeds, and scraping them
would conflict with the no-bypass rules. So the primary live-data route is a
**broker API that your own trading account gives you free access to**. Several
Indian brokers offer free REST + WebSocket market data to account holders — check
your broker's current terms and streaming symbol limits.

**Setup (once):**

1. Enable API access in your broker's developer console and create an app.
2. Note the API key and secret; put them in `.env`:

   ```bash
   BROKER_NAME=yourbroker
   BROKER_API_KEY=...
   BROKER_API_SECRET=...
   ```

**Daily (most brokers expire the session token every day):**

3. Open your broker's login URL in a browser and complete the login **yourself**,
   including 2FA.
4. Copy the resulting access token into `.env`:

   ```bash
   BROKER_ACCESS_TOKEN=...
   ```

5. Restart, or re-run the market-data job.

The system reads only the API key and the access token. **It never asks for,
receives or stores your broker password**, and it never performs the login for
you. When the token is missing or expired the dashboard says exactly that instead
of failing quietly, and the delayed fallback provider takes over — clearly
labelled DELAYED.

---

## 14. Managing the Hot Stocks watchlist

A short list of stocks you want followed closely, with its own dashboard tab.

**Adding.** By NSE symbol, BSE code or company name — all three resolve to the
same security through ISIN. If the input is ambiguous you are shown the matching
candidates and pick one; the system never silently guesses. Every stock row on
every other tab has an **Add to Hot Stocks** action. Bulk import/export via CSV.

**What watched stocks get:**

- **Always monitored**, even outside the scan universe or when the live feed's
  symbol limit is reached — watchlist stocks take priority.
- **Every new item alerts**: any new filing, news item, status change
  (REPORTED → CONFIRMED or DENIED), corporate action or movement alert, whatever
  its importance score.
- **Tighter thresholds**, per stock, falling back to the watchlist defaults:

  ```yaml
  hot_stocks:
    defaults:
      windows:
        - minutes: 15
          price_change_pct: 2
        - minutes: 60
          price_change_pct: 4
      volume_multiplier: 2.0
    overrides:
      ABC:
        price_above: 1250
        price_below: 1100
  ```

- **A pinned block at the top of the pre-market report.** Watched stocks with no
  news in the window are listed on one line (`No new items in window: ABC, XYZ`)
  — for a watched stock, "nothing happened" is useful information, and this is
  the one exception to the no-empty-entries rule.

**Each entry stores** the security, when it was added, your note on why, optional
tags, a pinned flag, an optional expiry (off by default) and optional per-stock
alert settings.

**Removing sets `removed_at` rather than deleting the row**, so later research
can still ask how watched stocks behaved after they were added.

**API:** `GET`/`POST`/`DELETE /api/watchlist`.

Watchlist membership affects display priority and alerting only. It never changes
a stored importance score.

---

## 15. Window coverage and gaps

This is how the system stays honest about what it does not have.

Every report shows what each source genuinely covered:

```text
WINDOW COVERAGE
NSE announcements:   Fri 15:00 -> Mon 08:30   complete
BSE announcements:   Fri 15:00 -> Mon 08:30   complete
Economic Times RSS:  Sun 22:40 -> Mon 08:30   GAP: Fri 15:00 -> Sun 22:40
```

The rules are deliberately conservative:

- A failed fetch covers **nothing**.
- A `date_range` source that queried the window covers **all** of it — an empty
  result then genuinely means "no news", which is real information.
- Any other source can only vouch for the span its items actually reach back to.
  If the oldest item in a feed is Sunday 22:40, everything before that is a gap.

**A report is never presented as complete when any source has a gap.** The stored
report keeps its coverage data, so an old report still shows its own gaps.

To close gaps, run [collector-only mode](#collector-only-mode) on a device that
stays on.

---

## 16. Historical analytics

The **History** tab (and `/api/history/...`) answers "what happened after
events like this?" from stored data only. Nothing on it is a forecast or a
recommendation, and nothing claims an event *caused* the move that followed.

### How a reaction is measured

For every event linked to a stock, the nightly `compute_event_reactions` job
(19:30 IST, after NSE's close file; also once at startup) works out:

- **the first session that could react** - from the NSE calendar: 07:40 on a
  trading day is met by that morning's open; 16:10 by the next session;
  Friday evening by Monday. Events published *during* market hours are
  marked, because that session's return includes trading from before the news.
- **the return from the last close before the event** - on that session, and
  1, 3, 5 and 10 sessions later; the opening gap; volume against the stock's
  own 20-session average; and the session *before* the news, to see whether
  the stock had already moved.
- **the market over the same sessions** - the median return of NSE main-board
  (EQ-series) stocks - so "beyond the market" means what it says.

Returns are chained session by session through NSE's own `PREV_CLOSE`, so an
ex-date adjustment is not read as a crash. A horizon that has not happened
yet, or a day the stock has no row, is left **empty with its reason** - never
filled with zero.

### What counts as one observation

One **stock on one reaction session**. PB Fintech's -36% day in September had
fourteen events attached; it is one observation, represented by its most
substantive event, and the others are counted as sharing it. Listing days
(measured from an issue price) and compliance paperwork (trading-window
closures and the like) are set aside and counted as set aside.

### What the tab shows

- **The five research questions** from spec section 11, each answered with
  the rule it rests on.
- **Search** over every previous event, with its reaction or the reason there
  is none, and a detail view with **earlier** similar events (same type and
  direction, before this one) for the same stock, sector and market.
- **What followed each kind of event**, at any horizon.
- **Backtest a rule** - event types, status, sentiment, when published,
  minimum importance, watched stocks only, sessions without other events -
  measured from the last close (gap included) or from the reaction session's
  open (what acting at once would have seen). Every result carries its
  caveats: no costs, no causation, statuses as they are today.
- **Did the ranking line up with what followed?** The Phase 5 importance
  score against the size of the move that followed (rank correlation, and in
  fifths), and whether the sentiment label matched the direction. The score
  is recomputed as it would have been at the time, **without** the abnormal-
  reaction factor - judging a score against a move it already contains would
  answer its own question.
- **Hot Stocks after they were added**, including removed entries.

### The rules, in `config.yaml`

```yaml
history:
  min_sample: 5              # below this, a count and nothing else
  small_sample: 20           # below this, figures are marked *
  unusual_volume_ratio: 2.0
  major_move_pct: 5.0
  pre_move_pct: 3.0
  pre_move_volume_ratio: 2.0
```

### Two data fixes Phase 9 made

- **A holiday stored as a copy of the day before.** Asked for Monday 14 Sep
  2026, NSE's archive returned the 11 Sep file, which was stored under the
  14th: a whole fake session, also counted in every 20-day volume baseline.
  The provider now checks each file's own `DATE1`; migration 016 removed the
  copy and recomputed the baselines.
- **Regulation citations typed as SEBI news.** "Pursuant to SEBI (Prohibition
  of Insider Trading) Regulations" made 2,356 trading-window closures and
  disclosures "SEBI" events, and "Regulation 29(2) of SEBI (Substantial
  Acquisition of Shares...)" made shareholding disclosures "acquisitions".
  Citations are now removed before keyword matching; migration 015
  reclassified the stored items (the old type is kept in each article's
  metadata). A database backup from before these migrations is in
  `data/backups/`.

---

## 17. Optional local AI

Spec section 25. **Off by default** (`local_ai.enabled: false`): nothing
calls a model, and every feature in this README works without one.

### Switching it on

1. Install [Ollama](https://ollama.com) and pull the model:
   `ollama pull llama3.1:8b` (or set another in `local_ai.model`).
2. In `config/config.yaml`, set `local_ai.enabled: true` and turn on the tasks
   you want under `local_ai.tasks`.
3. Restart. The **System** panel's *Local AI* block says whether the model is
   reachable and pulled; a startup warning says so too if it is not. Set
   `apply_changes: false` first if you would like to see what it would do
   before letting it change anything.

It runs every 30 minutes (`local_ai_review`), or on demand from the *Run now*
button or `POST /api/ai/run`. At most `max_calls_per_run` requests per run,
shared fairly between the tasks that are on.

### What it is asked, and what stops it

The model only ever sees cases the deterministic pipeline could not settle -
mostly items already parked in `review_queue` - never every article. Every
answer passes deterministic checks before anything changes:

| Task | What it is asked | What it cannot get past | Effect |
|---|---|---|---|
| `ambiguous_categorization` | break a tie the keyword classifier found | must pick one of the classifier's own options (or none); items the current classifier no longer finds ambiguous are closed **without** a model call | event type changed, recorded, reversible |
| `entity_normalization` | which listed company an event naming several is about | must quote the item, and the quote must contain a word that tells the chosen company apart from the other candidates | subject set only if verified |
| `event_summarization` | a one-to-two sentence summary of a multi-source event | no figure no report states, no cause no report claims, no "confirmed" no report says | shown as **AI summary**, beside the sources |
| `headline_shortening` | a shorter headline | only words already in the original | shown with an **AI** tag; the original is the tooltip and is never changed |
| `conflict_detection` | do the reports contradict each other? | each side of a contradiction must be quoted from its own report | flagged in `review_queue` for you; status never changed |
| `similar_event_review` | are two near-duplicates the same event? | an answer of yes, no or unsure | a second opinion only; nothing is merged |

Compliance paperwork (trading-window closures and the like) is not
summarised, shortened or checked for conflicts.

### What it never does

It never changes a confirmation status, a timestamp, a price or a financial
value, never replaces a source's own text, and never creates a security.
Every request, reply, verdict and change is stored in `ai_decisions` with the
previous values, and each applied change can be undone from the Local AI
block or `POST /api/ai/decisions/{id}/revert`.

If `local_ai.base_url` points at another machine, article text is sent
there; the dashboard and a startup warning both say so.

---

## Build phases

Each phase ends with tests run and results reported, then waits for review.

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Foundation: structure, SQLite, config, logging, scheduler, source interfaces | **complete** |
| 2 | News: 11 RSS/sitemap sources, extraction, timestamp normalization, filtering, deduplication, per-source coverage | **complete** |
| 3 | Official information: NSE, BSE, SEBI/RBI, corporate actions, clarification handling, confirmation-status engine | **complete** |
| 4 | Entity/event engine: ISIN security master, symbol history, sector mapping, corporate-action classification, event grouping, watchlist storage + API | **complete** |
| 5 | Pre-market engine: the window, sector → stock → news, Hot Stocks block, India Daybook, coverage report | **complete** |
| 6 | Market engine: live quotes, intraday, volume, movement detection, circuits, watchlist priority, alerts | **complete** |
| 7 | Why-is-stock-moving engine: investigation, timestamp correlation, evidence-based explanation | **complete** |
| 8 | Dashboard: all ten sections with real data | **complete** |
| 9 | Historical analytics: event reactions, similar-event analysis, backtesting | **complete** |
| 10 | Optional local AI (Ollama) for ambiguous cases only | **complete** |

`GET /api/sections` reports which dashboard sections have real data yet, and
`python run.py --list-jobs` shows which scheduled jobs are live versus pending.

---

## Project layout

```text
News/
├── backend/
│   ├── api/                 FastAPI app, routes, bootstrap, shared state
│   ├── config/              settings models, YAML + .env loading, paths
│   ├── database/            SQLite backend, schema, migrations, repositories
│   ├── market_calendar/     trading calendar, pre-market window
│   ├── sources/             NewsSource interface, registry, polite HTTP client
│   │   └── news/ nse/ bse/ company/
│   ├── collection/          pipeline orchestration and window coverage
│   ├── extraction/          article metadata and body extraction
│   ├── normalization/       timestamps, money/percent, headline text
│   ├── filtering/           relevance decisions
│   ├── categorization/      deterministic keyword classification
│   ├── deduplication/       similarity backends and event clustering
│   ├── market_data/         MarketDataProvider interface (+ providers/)
│   ├── scheduler/           APScheduler wrapper, job handlers
│   ├── models/              shared enums
│   ├── utils/               logging, timezone-aware time helpers
│   ├── history/             event reactions, statistics, backtests (Phase 9)
│   ├── local_ai/            optional Ollama tasks, guards, decisions (Phase 10)
│   ├── global_news/         Global News sub-tabs: News, Gov News, Trump, Rumours
│   ├── assistant/           the help assistant's guide
│   └── entities/ event_engine/ movement_scanner/ investigation/
│       premarket/ ranking/ alerts/ watchlist/ rendering/
├── config/                  config.yaml, holidays.yaml, sources.yaml
├── frontend/static/         dashboard (plain HTML/CSS/JS, served by FastAPI)
├── data/                    database, raw/, processed/, historical/, reports/, logs/
├── tests/
├── requirements.txt
├── .env.example
└── run.py
```

### Database

SQLite with WAL, foreign keys on, and forward-only versioned migrations. The
repository layer writes dialect-neutral SQL against a `Database` interface, so
PostgreSQL can be added later without rewriting the repositories.

All timestamps are stored as **UTC ISO-8601 with an explicit offset** and
displayed in IST. Unknown times stay `NULL`.

### Logs

`data/logs/stock_intelligence.log` (human-readable, IST) and
`stock_intelligence.jsonl` (one JSON object per line) — both rotating. Source
failures, missing market data and job outcomes have consistent structured shapes
so they can be analysed later.

---

## Testing

```bash
python -m pytest
```

```bash
python -m pytest tests/test_premarket_window.py -v
```

Phase 10 ships **1,114 tests**, all offline and deterministic - none needs a
model or a network connection. On top of Phase
1's coverage (time windows, database, repositories, scheduler gating,
configuration, logging, API) they cover:

- **timestamp parsing** - every format the shipped feeds emit, relative
  expressions, missing times, and implausible ones (a feed with a broken year
  must not poison a window)
- **value normalization** - Indian and international scales, the unit traps
  (`91,000 MW` is not ninety-one billion rupees), unconverted currencies
- **text** - the original headline survives cleaning unchanged
- **extraction** - JSON-LD, meta tags, `<time>`, byline, and a page with no
  date at all
- **classification** - deterministic sentiment, and that general market tone
  never flips a company event's own direction
- **filtering** - what is kept, what is dropped, and why
- **deduplication** - the same event from three sources, different companies
  and different amounts staying apart, rumour status, official confirmation,
  and `REPORTED -> CONFIRMED` / `REPORTED -> DENIED` with the history preserved
- **official adapters** - NSE's two distinct exchange timestamps, its null
  `caBroadcastDate`, BSE's scrip code packed into a feed title, and an
  exchange serving HTML instead of data being reported *unavailable* rather
  than as zero filings
- **the official record** - a mirrored feed never doubling a filing, two
  genuine filings from one feed never being merged, a corporate action
  storing before its security exists, and a feed that omits the broadcast
  time not erasing one another feed supplied
- **clarifications** - SEBI Regulation 30(11) rumour verifications and the
  exchange's own price/volume queries being recognised, and a clarification
  with no collected parent being reported as unlinked rather than dropped
- **the confirmed/unconfirmed split** - `/api/rumours` having no parameter
  that could return a confirmed item
- **the security master** - NSE's two differently-formatted equity files
  (spaces vs underscores, four-digit vs two-digit years), an HTML page being
  refused rather than parsed as CSV, a symbol-only row being upgraded when an
  ISIN appears rather than duplicated, and a refresh never blanking a known
  field
- **entity resolution** - the spec's own example resolving four ways to one
  security, two share classes of one company coming back as *ambiguous*, a
  partial name resolving to nothing, and a renamed security still resolving
  by its former symbol
- **the watchlist** - an ambiguous name refused with its candidates, a bulk
  CSV import skipping an ambiguous row rather than guessing, and removal
  keeping the row so a re-add revives the original `added_at`
- **importance ranking** - the same event always scoring the same, and an
  unavailable factor being *excluded* from the total rather than scored zero
  (a zero would quietly push every event down as though it had been checked)
- **the pre-market report** - the Monday window spanning the weekend, an
  event before the window excluded, no empty sector or stock, a rumour never
  appearing in a sector body, a compliance filing set aside and counted, and
  watchlist membership changing display order without changing any score
- **the India Daybook** - Positive → Neutral → Negative ordering with summary
  counts that match the lines, a non-confirmed line carrying its status tag,
  rumours excluded by default, and a capped Daybook **not** being all
  positive news (selection is by importance; the sentiment order is display
  only)
- **the movement scanner** - the spec's own +7%-in-two-hours trigger, a flat
  stock not triggering, a 5% band stock having its +7% threshold *skipped* and
  its circuit becoming the trigger instead, downside moves, a gap-up being
  distinguishable from a climb off an intraday low, a volume anomaly reported
  *unavailable* without a baseline rather than judged, one move producing one
  alert rather than three, and the cooldown both suppressing and expiring
- **market data** - an end-of-day quote always flagged delayed, a broker
  payload with no last price skipped rather than zeroed, an expired token
  producing an action the user can act on, a symbol nobody served reported
  missing, and the watchlist never trimmed to fit a provider's symbol cap
- **alerts** - a watched stock alerting regardless of importance score or
  quiet hours, a low-importance item suppressed *with its reason recorded*,
  and one failing channel not stopping the others
- **the investigation engine** - that **no permitted conclusion contains
  causal language** (the test scans every phrasing for "caused", "due to",
  "driven by" and nine more), all four timing relationships, a move that
  started first ruling the news out with the spec's own "preceded by 88
  minutes" wording, a sector-wide or market-wide move *not* being attributed
  to one company, and "no obvious news catalyst found" being reported rather
  than a near-miss being offered
- **the dashboard** - the Hot Stocks action present in every stock table
  (checked per tab, so a table that loses it fails by name), an ambiguous
  name refused with both candidates and nothing added, volume anomaly and
  volatility **blank with a stated reason** when too little history is
  stored, related news carrying its confirmation status, un-investigated
  moves saying so, and every published config flag actually being read
- **local AI** - disabled making no call at all, only queued cases being
  sent and within budget, and every guard: an answer outside the offered
  options, a quote not in the text, a figure no source states, a word a
  "shortened" headline did not have, a cause nobody claimed - all rejected;
  confirmation status never changed; every applied change reverted cleanly.
  The Ollama client is tested against Ollama's documented API shape
- **history** - reactions placed on the right NSE session (Friday after the
  close reacts on Monday, a holiday on the session after), returns chained
  through NSE's `PREV_CLOSE` so a bonus is not a crash, a horizon that has
  not happened being NULL rather than 0, a session missing from the stored
  files stopping the measurement, several events on one session counting
  once, statistics refusing small samples, headline answers drawn only from
  groups that are not small, and no answer, reading or caveat containing
  causal language
- **coverage** - the spec's Monday case: a gap when an RSS source no longer
  holds Friday-evening items
- **pipeline** - one broken feed does not stop the run

The live sources are checked separately, on demand:

```bash
python run.py --check-sources
```

---

## Data-quality rules

The system never:

- invents news, timestamps, prices or confirmation
- presents a rumour as a fact
- claims causation without evidence
- hides missing data

The system always:

- preserves the original source URL and the original headline unchanged
  (a display headline may be normalized; the original is never overwritten)
- preserves the source's own timestamps
- logs failed sources and missing market data
- shows stale-data warnings, source and status labels
- shows per-source window coverage, including gaps
- treats the ISIN as the security's identity. A filing that states an ISIN
  the security master lacks creates a new (unlisted) security only when the
  ISIN is valid, is for equity shares, and its symbol is free. NSE's
  announcement feed often states a company's *superseded* ISIN (from before
  a split or face-value change); when the issuer, security type, symbol and
  name all match and the serial is earlier, it is recorded as a former ISIN
  of that security. Anything else - a bond ISIN, a placeholder, another
  issuer's code under a taken symbol - is not adopted, and the reason is
  logged. Two companies are never merged.

---

## Licence

Personal research tool. Check each data source's terms before relying on it, and
respect their rate limits.
