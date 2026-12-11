# Contest Tracker Pro

A lightweight, Linear-inspired personal & shareable web app that tracks upcoming competitive programming contests across **Codeforces, LeetCode, CodeChef, and AtCoder**, paired with an intelligent **Smart Internship Practice Queue** for SDE internship and OA preparation.

**Live App:** [Contest Tracker Pro](https://contest-tracker-t98e.vercel.app/)

---

## Features

### 1. Live Contest Tracker
- **Multi-Platform Sync**: Automatically fetches upcoming & live contests from **Codeforces**, **LeetCode**, **CodeChef**, and **AtCoder** every **6 hours** (plus manual sync).
- **Views**: Grouped **Table** (`Live Now`, `Today`, `Tomorrow`, `This Week`, `Later`), **Weekly Calendar Grid**, and **Analytics**.
- **Classmate-Friendly**: Auto-converts times to each viewer's local timezone, includes **+ Google Calendar** links, live countdowns, and **1-click Copy Week** for group sharing.
- **Custom Platforms (Admin-Protected)**: Add custom JSON API, HTML (CSS selector), RSS/Atom, or iCal (`.ics`) sources behind an `ADMIN_PIN` lock with HMAC-SHA256 session tokens.

### 2. Smart Internship Practice Queue
- **Automated Problem Collection**: Pulls problems from the latest 10 completed contests per platform using verified public APIs (`codeforces.com/api`, `kenkoooo.com` AtCoder Problems, Zerotrac + LeetCode GraphQL, and CodeChef contest APIs) without fabricating missing metadata.
- **100-Point Internship Scoring Engine**:
  | Criterion | Weight |
  |---|---:|
  | OA & Interview Relevance | 35% |
  | DSA & Algorithmic Value | 25% |
  | Difficulty Suitability (`Easy 20% / Medium 60% / Hard 20%`) | 20% |
  | Topic Coverage Contribution | 10% |
  | Contest Recency | 10% |
- **Strict 20-Question Cap & Immediate Replenishment**:
  - Dynamically ranked into **Must Do (5)**, **Recommended (10)**, and **Stretch (5)** + candidate **Waitlist**.
  - Marking a problem **Solved** or **Skipped** runs an atomic SQLite `BEGIN IMMEDIATE` transaction that moves it to **Solved / Skipped History** and immediately promotes the best eligible candidate back to **20/20**.
  - **In Progress** problems are protected from eviction; full queues enforce a `+3.0` score margin before replacing `Not Started` items.
- **Linear-Inspired Productivity UI**:
  - Compact problem rows, `▶ Continue` resume banner, right-side **Detail Drawer** (metadata, verified preview, score breakdown, personal notes), three-dot actions menu, **Topic Coverage** chart in Analytics, and Light/Dark themes.
  - **Keyboard Shortcuts**: `/` Search · `R` Sync · `C` Calendar · `T` Theme · `J`/`K` Navigate · `Enter` Open Drawer · `S` Mark Solved · `I` Mark In Progress · `Esc` Close.

---

## Tech Stack
- **Backend**: Python 3.11, FastAPI, `httpx`, BeautifulSoup4
- **Database**: SQLite (`WAL` mode + `BEGIN IMMEDIATE` atomic transactions)
- **Frontend**: Vanilla HTML/CSS/JS (zero build step, fast edge delivery)
- **Deployment**: Vercel (`@vercel/python`) with 6-hour CDN edge caching + GitHub Actions fallback

---

## Run Locally

```powershell
# 1. Create virtual environment and install dependencies
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# 2. (Optional) Set Admin PIN for platform management
$env:ADMIN_PIN="your-secret-pin"

# 3. Start the server (or double-click start.bat)
.\.venv\Scripts\python.exe app.py
```

Open **http://127.0.0.1:8765** in your browser.

---

## Run Tests

```powershell
.\.venv\Scripts\python.exe test_practice_queue.py
```

Covers all 10 core scenarios: immediate replenishment on solve/skip, In Progress eviction protection, deduplication, partial adapter failure isolation, transaction rollback safety, queue cap enforcement, persistence across restarts, and relevance-over-recency ranking.

---

## Project Structure

```text
contest-tracker/
├── app.py                  # FastAPI server, Admin HMAC auth, scheduler & routes
├── fetchers.py             # Upcoming contest fetchers + custom platform engine
├── sync.py                 # Contest feed sync script
├── practice_db.py          # SQLite schema & atomic transaction helpers
├── practice_adapters.py    # Completed contest & problem adapters + validation
├── practice_scorer.py      # 100-point scoring & metadata-backed explanations
├── practice_service.py     # Queue management, replacement & replenishment
├── static/index.html       # Linear-inspired Pro frontend (Contests + Practice Queue)
├── api/index.py            # Vercel serverless entrypoint
├── vercel.json             # Vercel routing config
└── test_practice_queue.py  # 10-scenario verification test suite
```
