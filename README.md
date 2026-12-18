# Netflix & Chill 🍳🎬

> **Your food is getting cold. What are we watching tonight?**

Built at the **Claude Community × Apify Holiday Build Day**. Netflix & Chill picks **3 newly released movies** (one Drama, one Laughs, one Action) streaming on Netflix, Max, Prime and others. Each pick comes with a personal *"Because you watched…"* reason based on your own viewing history.

It treats movie night like a wine pairing:

| Weight | Signal | Source |
|---|---|---|
| **50%** | Your taste | Your Netflix viewing history (CSV export) |
| **40%** | What just dropped and what people think | Public web, scraped live by **Apify** |
| **10%** | Your plate, as a garnish | Optional food photo, read by **Claude vision** |

It also knows the time: on a weeknight it only picks movies short enough to get you to bed on time.

## Run it yourself

You need Python 3.10+, an [Anthropic API key](https://console.anthropic.com/) and an [Apify token](https://console.apify.com/settings/integrations).

```bash
git clone https://github.com/himakaryv/netflix-and-chill.git
cd netflix-and-chill
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # then paste your two keys into .env
python app.py
```

Open <http://localhost:5050>. Open it a minute early: Apify stocks a "pantry" of new releases in the background on startup (cached in `pantry.json`), and the footer counter fills up as it goes. Then click **▶ Play tonight**.

Each run makes real Claude and Apify calls, so it uses a little of your credits.

### Use your own Netflix history

The repo ships with a synthetic history in `sample_data/` so it works out of the box. To personalize it, export yours (Netflix → Account → Profile → Viewing activity → Download all) and save it next to `app.py` as `NetflixViewingHistory.csv`. It is gitignored and never leaves your machine, apart from the title list sent to Claude to write your picks.

Optional extras in the UI: a food photo (HEIC is converted with macOS `sips`), and an X or Instagram handle for more taste signal. For background music, put any file named `music.mp3` next to `app.py`.

## How it works

```
server start ──► Apify "pantry" pre-scrape (background thread, cached to pantry.json)
                   ├─ Rotten Tomatoes · new at home
                   ├─ What's on Netflix · new releases
                   ├─ JustWatch · new across platforms + popular now
                   └─ Google Search · new on Max / Prime / Apple TV+

click ▶ Play tonight
   ├─ Netflix CSV → recent watched titles
   ├─ optional: food photo, X handle, Instagram
   ├─ Claude (tool use: serve_menu) → headline, taste, 3 picks with "Because you…", % match
   ├─ Apify X buzz on the 3 picks
   └─ posters: iTunes Search API → Wikipedia REST summary (no keys)
```

Stack: Python + Flask (`app.py`), single-file vanilla HTML/CSS/JS frontends (`templates/`), Anthropic Python SDK, Apify REST API.

## Files

| Path | What |
|---|---|
| `app.py` | Flask server: routes, Apify scraping, Claude calls, poster lookup |
| `templates/v4.html` | Main UI (served at `/` and `/v4`) |
| `templates/v2.html`, `v3.html`, `index.html` | Earlier UI iterations |
| `sample_data/` | Synthetic viewing history for demos |

Config: `ANTHROPIC_API_KEY`, `APIFY_TOKEN` (required); `CLAUDE_MODEL`, `PORT` (optional).
