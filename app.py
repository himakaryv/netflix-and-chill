"""Netflix & Chill — snap your plate, get the perfect movie for tonight.

Claude reads the dish photo + your Netflix history + your recent X posts,
Apify scrapes X and checks where each pick is streaming.
"""
import base64, csv, json, os, re, subprocess, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from anthropic import Anthropic
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")

MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
APIFY = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
LAST = ROOT / "last_result.json"

app = Flask(__name__, static_folder=None)


# ---------- Netflix history ----------
def netflix_titles(limit=120):
    files = sorted(ROOT.glob("NetflixViewingHistory*.csv"), key=lambda p: p.stat().st_size, reverse=True)
    if not files:  # no personal export: fall back to the synthetic demo history
        files = sorted((ROOT / "sample_data").glob("*.csv"))
    if not files:
        return [], 0
    seen, out, total = set(), [], 0
    with open(files[0], newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            total += 1
            show = row.get("Title", "").split(":")[0].strip()
            if show and show not in seen:
                seen.add(show)
                out.append(show)
    return out[:limit], total


# ---------- Apify ----------
def apify_run(actor, payload, timeout=60, memory=1024):
    token = os.getenv("APIFY_TOKEN")
    if not token:
        raise RuntimeError("no APIFY_TOKEN")
    for attempt in range(4):
        r = requests.post(APIFY.format(actor=actor),
                          params={"token": token, "timeout": timeout, "memory": memory},
                          json=payload, timeout=timeout + 15)
        if r.status_code == 402 and attempt < 3:  # account memory limit: wait for a slot
            time.sleep(4 + attempt * 3)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Apify {r.status_code}: {r.text[:120]}")
        return r.json()


def fetch_tweets(handle):
    t0 = time.time()
    handle = handle.strip().lstrip("@")
    if not handle:
        return {"ok": False, "note": "no handle", "tweets": [], "secs": 0}
    try:
        items = apify_run("apidojo~tweet-scraper",
                          {"twitterHandles": [handle], "maxItems": 60, "sort": "Latest"}, timeout=50)
        tweets = [i.get("text") or i.get("fullText") for i in items if isinstance(i, dict)]
        tweets = [t for t in tweets if t][:60]
        return {"ok": bool(tweets), "tweets": tweets, "secs": round(time.time() - t0, 1),
                "note": f"{len(tweets)} posts from @{handle}"}
    except Exception as e:
        return {"ok": False, "tweets": [], "secs": round(time.time() - t0, 1), "note": str(e)[:120]}


PLATFORMS = [("Netflix", r"netflix\.com|\bnetflix\b"), ("Max", r"\bhbo\s?max\b|max\.com|\bon max\b"),
             ("Prime Video", r"primevideo|prime video|amazon\.com/.*dp"), ("Hulu", r"\bhulu\b"),
             ("Disney+", r"disneyplus|disney\+"), ("Apple TV", r"tv\.apple|apple tv"),
             ("Peacock", r"peacock"), ("Paramount+", r"paramount\+|paramountplus"),
             ("Criterion", r"criterionchannel|criterion channel")]


def where_to_stream(picks):
    t0 = time.time()
    queries = [f'{p["title"]} {p.get("year", "")} movie where to watch streaming' for p in picks]
    try:
        items = apify_run("apify~google-search-scraper",
                          {"queries": "\n".join(queries), "maxPagesPerQuery": 1,
                           "resultsPerPage": 10, "countryCode": "us"}, timeout=50)
        by_q = {}
        for it in items:
            term = (it.get("searchQuery") or {}).get("term", "")
            blob = " ".join(f'{o.get("title","")} {o.get("url","")} {o.get("description","")}'
                            for o in it.get("organicResults", [])).lower()
            by_q[term] = blob
        for p, q in zip(picks, queries):
            blob = by_q.get(q, "")
            p["streaming"] = [name for name, rx in PLATFORMS if re.search(rx, blob)][:3]
        return {"ok": True, "secs": round(time.time() - t0, 1), "note": f"{len(items)} searches"}
    except Exception as e:
        return {"ok": False, "secs": round(time.time() - t0, 1), "note": str(e)[:120]}


# ---------- Claude ----------
def to_jpeg_b64(raw, filename):
    """Convert anything (incl. iPhone HEIC) to a ≤1568px JPEG using macOS sips."""
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / ("in" + (Path(filename).suffix or ".jpg"))
        dst = Path(d) / "out.jpg"
        src.write_bytes(raw)
        subprocess.run(["sips", "-s", "format", "jpeg", "-Z", "1568", str(src), "--out", str(dst)],
                       capture_output=True, check=True)
        return base64.b64encode(dst.read_bytes()).decode()


PROMPT = """You are "Netflix & Chill", a witty movie-night sommelier. The user is a former
professional food photographer and a musician. They just cooked the dish in the photo,
the food is getting cold, and they need a movie NOW.

Context: it is {when}. {time_rule}
Their recent Netflix history (most recent first): {netflix}
Their recent X posts: {tweets}

Rules: real feature films only (no shorts, no creator/YouTube content, no TV episodes).
Exactly 3 picks: one "Drama", one "Laughs", one "Action". Each must pair with the dish's mood,
flavor, and cuisine, AND fit their taste. Prefer things they have NOT already watched.

Return ONLY JSON:
{{"dish": "short dish name",
 "tags": ["4 one-word mood/flavor tags"],
 "compliment": "Nice plate, chef. + one punchy, specific photographer critique of THIS photo (light, angle, steam, hero element) - max 22 words",
 "cool_minutes": integer minutes the dish stays perfect,
 "taste": "max 14 words: what their Netflix + X say about them",
 "picks": [{{"genre": "Drama|Laughs|Action", "title": "", "year": 0, "runtime_min": 0,
   "why": "max 20 words: why it pairs with this dish tonight"}}],
 "album": "Artist - Album to play while plating (max 8 words)"}}"""


def ask_claude(img_b64, when, time_rule, netflix, tweets):
    client = Anthropic()
    msg = client.messages.create(
        model=MODEL, max_tokens=1200,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img_b64}},
            {"type": "text", "text": PROMPT.format(
                when=when, time_rule=time_rule,
                netflix="; ".join(netflix[:80]) or "unknown",
                tweets=" | ".join(t.replace("\n", " ")[:200] for t in tweets[:40]) or "unavailable")},
        ]}])
    text = "".join(b.text for b in msg.content if b.type == "text")
    return json.loads(text[text.find("{"): text.rfind("}") + 1])


# ---------- routes ----------
@app.get("/")
def index():
    return send_from_directory(ROOT / "templates", "v4.html")


@app.post("/api/pair")
def pair():
    t0 = time.time()
    load_dotenv(ROOT / ".env", override=True)  # pick up keys added while running
    photo = request.files.get("photo")
    if not photo:
        return jsonify(error="Drop a photo of your plate first"), 400
    handle = request.form.get("handle", "")
    when = request.form.get("when", "a weeknight evening")
    mins_left = int(request.form.get("mins_to_bed", "180") or 180)
    weekend = request.form.get("weekend") == "1"
    max_run = max(85, mins_left - 20)
    time_rule = (f"Weekend: any runtime is fine." if weekend else
                 f"Weeknight: every movie must be under {max_run} minutes so they're in bed on time.")

    with ThreadPoolExecutor(2) as ex:
        f_tw = ex.submit(fetch_tweets, handle)
        f_img = ex.submit(to_jpeg_b64, photo.read(), photo.filename or "x.jpg")
        netflix, total = netflix_titles()
        tw, img = f_tw.result(), f_img.result()

    try:
        out = ask_claude(img, when, time_rule, netflix, tw["tweets"])
    except Exception as e:
        if LAST.exists():
            cached = json.loads(LAST.read_text())
            cached["fallback"] = f"Claude error, showing last result: {str(e)[:80]}"
            return jsonify(cached)
        return jsonify(error=f"Claude error: {e}"), 500

    stream = where_to_stream(out.get("picks", []))
    out["sources"] = {
        "netflix": {"ok": total > 0, "note": f"{total} titles watched"},
        "x": {"ok": tw["ok"], "note": tw["note"], "secs": tw["secs"]},
        "stream": stream,
    }
    out["max_runtime"] = None if weekend else max_run
    out["secs"] = round(time.time() - t0, 1)
    LAST.write_text(json.dumps(out))
    return jsonify(out)


# ================= v2: Tonight's Menu (pre-scraped pantry, optional photo/socials) =================
import threading
LAST2 = ROOT / "last_tonight.json"
PANTRY_FILE = ROOT / "pantry.json"

PAGES = [
    ("Rotten Tomatoes · new at home", "https://www.rottentomatoes.com/browse/movies_at_home/sort:newest"),
    ("Rotten Tomatoes · best new streaming", "https://www.rottentomatoes.com/browse/movies_at_home/sort:popular"),
    ("What's on Netflix · new releases", "https://www.whats-on-netflix.com/whats-new/"),
    ("JustWatch · new across all platforms", "https://www.justwatch.com/us/new"),
    ("JustWatch · popular right now", "https://www.justwatch.com/us/movies"),
]
BUZZ_TERMS = ["new on Netflix movie", "just watched movie Netflix", "new on Max movie",
              "Prime Video new movie", "#NowWatching movie", "best movie this week streaming"]
PANTRY = {"ready": False, "sources": [], "texts": {}, "scraped_count": 0}


def _timed(name, fn):
    t0 = time.time()
    try:
        text, n, note = fn()
        return {"name": name, "ok": n > 0, "items": n, "secs": round(time.time() - t0, 1),
                "note": note, "text": text}
    except Exception as e:
        return {"name": name, "ok": False, "items": 0, "secs": round(time.time() - t0, 1),
                "note": str(e)[:90], "text": ""}


def _item_text(it):
    for k in ("markdown", "text"):
        if isinstance(it.get(k), str) and it[k].strip():
            return it[k]
    return ""


def _clean_md(md):
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", md)             # images
    md = re.sub(r"\]\((https?://[^)]*)\)", lambda m: "](" + m.group(1)[-60:] + ")", md)  # shorten links
    return re.sub(r"\n{2,}", "\n", md)


def scrape_page(url):
    def run():
        items = apify_run("apify~rag-web-browser",
                          {"query": url, "maxResults": 1, "outputFormats": ["markdown"]}, timeout=90)
        text = _clean_md("\n".join(_item_text(i) for i in items))
        return text[:12000], (1 if len(text) > 500 else 0), f"{len(text)//1000}k chars"
    return run


def scrape_x_buzz_general():
    items = apify_run("apidojo~tweet-scraper", {"searchTerms": BUZZ_TERMS, "maxItems": 300, "sort": "Top"},
                      timeout=120)
    txt = [f'@{(i.get("author") or {}).get("userName","?")}: {(i.get("text") or "").replace(chr(10)," ")[:200]}'
           for i in items if isinstance(i, dict) and i.get("text")]
    return "\n".join(txt[:150]), len(txt), f"{len(txt)} public posts"


def scrape_google():
    items = apify_run("apify~google-search-scraper",
                      {"queries": "new movies on HBO Max this week\nnew movies on Prime Video this week\nnew movies Apple TV+ this week\nbest new movies streaming this week",
                       "maxPagesPerQuery": 1, "resultsPerPage": 10, "countryCode": "us", "languageCode": "en"},
                      timeout=150, memory=2048)
    lines = [f'- {o.get("title","")}: {o.get("description","")}' for it in items for o in it.get("organicResults", [])]
    return "\n".join(lines)[:8000], len(lines), f"{len(lines)} results"


def fill_pantry():
    jobs = [(n, scrape_page(u)) for n, u in PAGES]
    jobs += [("Google · new on Max / Prime / Apple TV", scrape_google)]
    results = []

    def one(j):
        r = _timed(*j)
        results.append(r)
        PANTRY["sources"] = [{k: v for k, v in x.items() if k != "text"} for x in results]
        PANTRY["scraped_count"] = sum(x["items"] for x in results)
        PANTRY["texts"][r["name"]] = r["text"]
        if len(results) >= 3 and sum(x["ok"] for x in results) >= 3:
            PANTRY["ready"] = True   # enough to serve; rest keeps streaming in
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(one, jobs))
    PANTRY["ready"] = True
    PANTRY_FILE.write_text(json.dumps(PANTRY))
    print("PANTRY done", PANTRY["scraped_count"], flush=True)


def start_pantry():
    if PANTRY_FILE.exists():  # warm start from last scrape, then refresh live
        try:
            PANTRY.update(json.loads(PANTRY_FILE.read_text()))
        except Exception:
            pass
    threading.Thread(target=fill_pantry, daemon=True).start()


def scrape_user_x(handle):
    r = fetch_tweets(handle)
    if not r["ok"]:
        raise RuntimeError(r["note"])
    return " | ".join(t.replace("\n", " ")[:200] for t in r["tweets"][:40]), len(r["tweets"]), r["note"]


def scrape_insta(handle):
    h = handle.strip().lstrip("@")
    items = apify_run("apify~instagram-scraper",
                      {"directUrls": [f"https://www.instagram.com/{h}/"], "resultsType": "posts", "resultsLimit": 30},
                      timeout=90)
    caps = [(i.get("caption") or "").replace("\n", " ")[:200] for i in items if isinstance(i, dict)]
    caps = [c for c in caps if c]
    return " | ".join(caps), len(caps), f"{len(caps)} posts from @{h}"


def scrape_buzz(picks):
    items = apify_run("apidojo~tweet-scraper",
                      {"searchTerms": [f'"{p["title"]}"' for p in picks], "maxItems": 45, "sort": "Top"}, timeout=60)
    for p in picks:
        p["buzz"] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        text = it.get("text") or ""
        user = (it.get("author") or {}).get("userName", "someone")
        for p in picks:
            if p["title"].lower() in text.lower() and len(p["buzz"]) < 2:
                p["buzz"].append({"user": user, "text": re.sub(r"https://t\.co/\S+", "", text)[:220]})
    return "", len(items), f"{len(items)} posts on tonight's picks"


PROMPT2 = """You are "Netflix & Chill", a movie-night sommelier. Today is {when}. {time_rule}

Weigh the decision like this:
- 50%: the user's own Netflix watch history (their real taste).
- 40%: what's FRESHLY RELEASED on streaming right now + what people on X are saying (live scraped data below).
- 10%: the food they just made (if any), a fun garnish, not the main driver.

LIVE SCRAPED DATA (public web, scraped by Apify):
{scraped}

USER'S NETFLIX HISTORY (most recent first): {netflix}
USER'S OWN SOCIAL POSTS (optional): {social}
FOOD: {food}

Pick exactly 3 RECENTLY RELEASED feature films (released in the last few months, newest preferred)
streaming now on Netflix, Max, Prime Video, Apple TV+, Hulu, Disney+ or similar: one "Drama", one
"Laughs", one "Action". No shorts, no creator content, no TV series, nothing already in their history.

Call serve_menu. headline: max 8 words, witty menu style. taste: max 16 words on what their history says.
why: max 16 words. MUST start with "Because you" and name 1-2 SPECIFIC titles from their Netflix history (e.g. "Because you rewatch The Proposal and Your Place or Mine, this sunny rom-com fits."). Food only lightly.
match: an integer 90-99 (Netflix-style % match).
dish (only if food given): name + note (max 14 words, a photographer's compliment)."""

_S = {"type": "string"}
MENU_TOOL = {"name": "serve_menu", "description": "Serve tonight's 3-course movie menu.",
             "input_schema": {"type": "object", "required": ["headline", "taste", "picks"], "properties": {
                 "headline": _S, "taste": _S,
                 "dish": {"type": "object", "properties": {"name": _S, "note": _S}},
                 "picks": {"type": "array", "items": {"type": "object",
                     "required": ["genre", "title", "year", "runtime_min", "release_date", "platform", "why"],
                     "properties": {"genre": {"type": "string", "enum": ["Drama", "Laughs", "Action"]},
                                    "title": _S, "year": {"type": "integer"}, "runtime_min": {"type": "integer"},
                                    "release_date": _S, "platform": _S, "why": _S, "match": {"type": "integer"}}}}}}}


def find_poster(title, year=None):
    try:
        r = requests.get("https://itunes.apple.com/search",
                         params={"term": title, "media": "movie", "limit": 5, "country": "us"}, timeout=4).json()
        res = r.get("results", [])
        best = next((x for x in res if x.get("trackName", "").lower().startswith(title.lower())), None) or (res[0] if res else None)
        if best and best.get("artworkUrl100"):
            return best["artworkUrl100"].replace("100x100", "600x900")
    except Exception:
        pass
    for page in (f"{title} ({year} film)", f"{title} (film)"):
        try:
            r = requests.get("https://en.wikipedia.org/api/rest_v1/page/summary/" + page.replace(" ", "_"),
                             headers={"User-Agent": "netflix-and-chill-demo"}, timeout=4).json()
            src = (r.get("originalimage") or r.get("thumbnail") or {}).get("source")
            if src:
                return src
        except Exception:
            pass
    return None


@app.get("/v4")
def v4():
    return send_from_directory(ROOT / "templates", "v4.html")


@app.get("/music.mp3")
def music():
    # Optional: drop any audio file named music.mp3 next to app.py (not shipped; copyright)
    if not (ROOT / "music.mp3").exists():
        return ("", 404)
    return send_from_directory(ROOT, "music.mp3", mimetype="audio/mpeg")


@app.get("/v3")
def v3():
    return send_from_directory(ROOT / "templates", "v3.html")


@app.get("/v2")
def v2():
    return send_from_directory(ROOT / "templates", "v2.html")


@app.get("/api/status")
def status():
    return jsonify(ready=PANTRY["ready"], sources=PANTRY["sources"], scraped_count=PANTRY["scraped_count"])


@app.post("/api/refresh")
def refresh():
    threading.Thread(target=fill_pantry, daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/tonight")
def tonight():
    t0 = time.time()
    load_dotenv(ROOT / ".env", override=True)
    f = request.form
    handle, insta = f.get("handle", "").strip(), f.get("insta", "").strip()
    when = f.get("when", "a weeknight evening")
    weekend = f.get("weekend") == "1"
    max_run = max(85, int(f.get("mins_to_bed") or 180) - 20)
    time_rule = ("Weekend: any runtime is fine." if weekend else
                 f"Weeknight: every movie must be under {max_run} minutes.")
    photo = request.files.get("photo")

    for _ in range(60):  # wait for the pantry if the server just started
        if PANTRY["ready"]:
            break
        time.sleep(1)

    extra = []
    if handle:
        extra.append((f"X · @{handle.lstrip('@')}", lambda: scrape_user_x(handle)))
    if insta:
        extra.append((f"Instagram · @{insta.lstrip('@')}", lambda: scrape_insta(insta)))
    img = None
    with ThreadPoolExecutor(3) as ex:
        fut_img = ex.submit(to_jpeg_b64, photo.read(), photo.filename or "x.jpg") if photo else None
        user_res = list(ex.map(lambda j: _timed(*j), extra))
        if fut_img:
            try:
                img = fut_img.result()
            except Exception:
                img = None

    netflix, total = netflix_titles(150)
    scraped = "\n\n".join(f"### {k}\n{v}" for k, v in PANTRY["texts"].items() if v)
    social = " || ".join(r["text"] for r in user_res if r["ok"]) or "not provided"
    sources = [{"name": "Netflix · your history", "ok": total > 0, "items": total, "secs": 0, "note": f"{total} titles"}]
    sources += PANTRY["sources"] + [{k: v for k, v in r.items() if k != "text"} for r in user_res]

    content = []
    if img:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img}})
    content.append({"type": "text", "text": PROMPT2.format(
        when=when, time_rule=time_rule, scraped=scraped[:45000], netflix="; ".join(netflix),
        social=social[:6000], food="see attached photo" if img else "none tonight")})
    try:
        c0 = time.time()
        msg = Anthropic().messages.create(model=MODEL, max_tokens=12000, tools=[MENU_TOOL],
                                          messages=[{"role": "user", "content": content}])
        out = next((b.input for b in msg.content if b.type == "tool_use"), None)
        if not out or not out.get("picks"):
            raise RuntimeError(f"no menu (stop={msg.stop_reason})")
        sources.append({"name": "Claude · plating the menu", "ok": True, "items": 3,
                        "secs": round(time.time() - c0, 1), "note": MODEL})
    except Exception as e:
        if LAST2.exists():
            cached = json.loads(LAST2.read_text())
            cached["fallback"] = str(e)[:100]
            return jsonify(cached)
        return jsonify(error=f"{e}", sources=sources), 500

    with ThreadPoolExecutor(4) as ex:
        fb = ex.submit(_timed, "X · buzz on tonight's picks", lambda: scrape_buzz(out["picks"]))
        posters = list(ex.map(lambda p: find_poster(p["title"], p.get("year")), out["picks"]))
        buzz = fb.result()
    for p, url in zip(out["picks"], posters):
        p["poster"] = url
    sources.append({k: v for k, v in buzz.items() if k != "text"})
    out["sources"] = sources
    out["scraped_count"] = sum(s.get("items", 0) for s in sources if not s["name"].startswith("Netflix"))
    out["secs"] = round(time.time() - t0, 1)
    LAST2.write_text(json.dumps(out))
    return jsonify(out)


start_pantry()


if __name__ == "__main__":
    app.run(port=int(os.getenv("PORT", 5050)), debug=False, threaded=True)
