# Contest Tracker

Lightweight personal contest tracker for **LeetCode, Codeforces, AtCoder, CodeChef**, and any custom platforms you add from the app UI.

## Run Locally
Double-click `start.bat` (or run `.\.venv\Scripts\python.exe app.py`) and open `http://127.0.0.1:8765`.

## Enable Free 24/7 Cloud Sync (Runs Even When Laptop Is Closed)
1. Create a free GitHub repository (public or private) and push this folder to `main`.
2. GitHub Actions (`.github/workflows/sync-contests.yml`) will automatically run every **6 hours** and update `data/contests.json` (you can also trigger it manually from the **Actions** tab).
3. In the app UI, click **☁ Cloud Sync** and paste your raw feed URL:
   `https://raw.githubusercontent.com/<YOUR_USER>/<YOUR_REPO>/main/data/contests.json`
   *(For a public repo, no token is needed. Whenever you open your laptop, the app immediately pulls the latest cloud snapshot.)*
