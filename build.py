#!/usr/bin/env python3
"""
TV Time Personal Archive — build script.

Parses the non-personal CSVs from a TV Time GDPR export into a clean data model,
fetches poster artwork (no API key — reads the public TMDB site + image CDN), and
emits everything the offline viewer (index.html) needs:  data.js, posters/, exports/.

Usage:
    python build.py <export.zip|folder>    # full build; downloads & bakes posters
    python build.py <...> --link-only       # resolve poster URLs but don't download images
    python build.py <...> --no-posters       # skip artwork entirely

Only reads the show/movie/watch files. Personal files (user*, tokens, auth,
ip, facebook, social, device, friend, session, ad_*, appsflyer) are never touched.
"""

import argparse, csv, json, os, sys, re, shutil, tempfile, time, zipfile
import urllib.parse, urllib.request, urllib.error
from collections import Counter, defaultdict
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
APP_TEMPLATE = os.path.join(HERE, "app", "index.html")

# Set by main() once the CLI args are resolved.
SRC = OUT = POSTERS = EXPORTS = ""
POSTERS_ON = True

# A file that must exist for a folder to count as a valid TV Time export.
MARKER = "user_tv_show_data.csv"

def find_src(root):
    """Locate the folder holding the export CSVs (root or a nested subfolder)."""
    if os.path.isfile(os.path.join(root, MARKER)):
        return root
    for dirpath, _dirs, files in os.walk(root):
        if MARKER in files:
            return dirpath
    return None

def resolve_input(path, password):
    """Return a directory of CSVs, extracting a .zip (optionally password-protected) if needed."""
    path = os.path.abspath(os.path.expanduser(path))
    if os.path.isdir(path):
        src = find_src(path)
        if not src:
            sys.exit(f"error: no {MARKER} found under {path} — is this a TV Time export?")
        return src
    if zipfile.is_zipfile(path):
        dest = os.path.join(tempfile.gettempdir(), "tvtime_export_" + str(abs(hash(path)) % 10**8))
        os.makedirs(dest, exist_ok=True)
        try:
            with zipfile.ZipFile(path) as zf:
                zf.extractall(dest, pwd=password.encode() if password else None)
        except (RuntimeError, NotImplementedError) as e:
            sys.exit(f"error: could not extract {path} ({e}).\n"
                     "TV Time zips are password-protected (the password is in the 2nd email).\n"
                     "Pass it with --password, or unzip manually and point me at the folder instead.")
        src = find_src(dest)
        if not src:
            sys.exit(f"error: no {MARKER} inside {path}.")
        return src
    sys.exit(f"error: {path} is not a folder or a .zip file.")

# ---------------------------------------------------------------- CSV helpers
csv.field_size_limit(10_000_000)

def rows(name):
    """Yield dict rows from a source CSV; empty if the file is missing."""
    path = os.path.join(SRC, name)
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            yield r

def to_int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default

def truthy(v):
    """Accept any of TV Time's boolean spellings (1 / true / yes)."""
    return (v or "").strip().lower() in ("1", "true", "yes")

def year_of(datestr):
    if not datestr:
        return None
    m = re.match(r"(\d{4})", datestr.strip())
    return int(m.group(1)) if m else None

def date_only(datestr):
    return (datestr or "").strip()[:10] or None

def epoch_to_iso(ep):
    try:
        return datetime.fromtimestamp(int(ep), tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return None

def reaction_key(vote_key):
    """vote_key = {entity_id}-{user_id}-{reaction_key}; last segment is the key."""
    if not vote_key:
        return None
    return vote_key.rsplit("-", 1)[-1] or None

# ---------------------------------------------------------------- reactions
def load_reactions():
    """Return (movie_reactions{uuid->[keys]}, ep_reactions{epId->[keys]})."""
    mv, ep = defaultdict(list), defaultdict(list)
    files = [
        ("ratings-live-votes.csv",       "uuid",       "episode_id"),
        ("ratings-v2-prod-votes.csv",     "uuid",       "episode_id"),
        ("ratings-3-prod-episode_votes.csv", None,      "episode_id"),
        ("ratings-prod-episode_votes.csv",   None,      "episode_id"),
        ("emotions-live-votes.csv",       "uuid",       "episode_id"),
        ("emotions-v2-prod-votes.csv",    "uuid",       "episode_id"),
        ("emotions-3-prod-episode_votes.csv", None,     "episode_id"),
    ]
    for fname, uuid_col, ep_col in files:
        for r in rows(fname):
            k = reaction_key(r.get("vote_key"))
            if not k:
                continue
            uid = (r.get(uuid_col) or "").strip() if uuid_col else ""
            eid = (r.get(ep_col) or "").strip()
            if eid and eid != "0":            # a TVDB episode id (episode rows may also carry a uuid)
                ep[eid].append(k)
            elif uid and "-" in uid:          # a movie/entity uuid
                mv[uid].append(k)
    # legacy episode_emotion.csv
    for r in rows("episode_emotion.csv"):
        eid = (r.get("episode_id") or "").strip()
        emo = (r.get("emotion_id") or "").strip()
        if eid and emo:
            ep[eid].append(emo)
    return mv, ep

# ---------------------------------------------------------------- lists
def load_lists():
    """Parse favorite series (TVDB ids) and favorite movies (uuids) from the Go-map dump."""
    fav_series, fav_movies = set(), set()
    for r in rows("lists-prod-lists.csv"):
        skey = (r.get("s_key") or "").strip()
        objs = r.get("objects") or ""
        if skey == "favorite-series":
            for m in re.finditer(r"id:(\d+)\s+type:series", objs):
                fav_series.add(m.group(1))
        elif skey == "favorite-movies":
            for m in re.finditer(r"type:movie\s+uuid:([0-9a-f-]{36})", objs):
                fav_movies.add(m.group(1))
            for m in re.finditer(r"uuid:([0-9a-f-]{36})", objs):
                fav_movies.add(m.group(1))
    return fav_series, fav_movies

# ---------------------------------------------------------------- shows
def load_shows(ep_reactions, fav_series):
    shows = {}  # tvdb_id -> record

    for r in rows("user_tv_show_data.csv"):
        tid = (r.get("tv_show_id") or "").strip()
        if not tid:
            continue
        shows[tid] = {
            "name": r.get("tv_show_name", "").strip(),
            "tvdbId": tid,
            "epsSeen": to_int(r.get("nb_episodes_seen")),
            "followed": truthy(r.get("is_followed")),
            "favorite": tid in fav_series or truthy(r.get("is_favorited")),
            "archived": False,
            "watchlist": False,
            "diffusion": "",
            "createdAt": None, "updatedAt": None,
            "starRating": None,
            "reactions": 0,
            "addiction": None,
            "lastEpisode": None,
            "poster": None,
        }

    for r in rows("followed_tv_show.csv"):
        tid = (r.get("tv_show_id") or "").strip()
        s = shows.get(tid)
        if not s:
            continue
        s["archived"] = truthy(r.get("archived"))
        s["diffusion"] = (r.get("diffusion") or "").strip()
        s["createdAt"] = date_only(r.get("created_at"))
        s["updatedAt"] = date_only(r.get("updated_at"))

    for r in rows("show_addiction_score.csv"):
        tid = (r.get("tv_show_id") or "").strip()
        s = shows.get(tid)
        if s:
            s["addiction"] = {
                "daily": to_int(r.get("daily_score")),
                "weekly": to_int(r.get("weekly_score")),
                "monthly": to_int(r.get("monthly_score")),
                "last": epoch_to_iso(r.get("last_action_timestamp")),
            }

    for r in rows("show_seen_episode_latest.csv"):
        tid = (r.get("tv_show_id") or "").strip()
        s = shows.get(tid)
        if s:
            s["lastEpisode"] = {"episodeId": (r.get("episode_id") or "").strip(),
                                "date": date_only(r.get("updated_at"))}

    for r in rows("user_show_special_status.csv"):
        tid = (r.get("tv_show_id") or "").strip()
        s = shows.get(tid)
        if s and (r.get("status") or "").strip() == "for_later":
            s["watchlist"] = True
        elif not s and (r.get("status") or "").strip() == "for_later":
            shows[tid] = {"name": r.get("tv_show_name", "").strip(), "tvdbId": tid,
                          "epsSeen": 0, "followed": False, "favorite": tid in fav_series,
                          "archived": False, "watchlist": True, "diffusion": "",
                          "createdAt": date_only(r.get("created_at")), "updatedAt": None,
                          "starRating": None, "reactions": 0, "addiction": None,
                          "lastEpisode": None, "poster": None}

    for r in rows("tv_show_rate.csv"):
        tid = (r.get("tv_show_id") or "").strip()
        s = shows.get(tid)
        if s:
            s["starRating"] = to_int(r.get("rating")) or None

    # per-show reaction counts, by matching this show's episode ids (from tracking)
    return shows

# ---------------------------------------------------------------- episodes
def load_episodes(shows, ep_reactions):
    """Episode check-ins (canonical: tracking-prod-records-v2, gsi carries watch epoch)."""
    episodes = []
    # distinct reacted episodes per show, joined on the stable TheTVDB series id
    # (not series name — names can repeat across reboots/regional variants)
    react_eps = defaultdict(set)
    for r in rows("tracking-prod-records-v2.csv"):
        key = (r.get("key") or "").strip()
        if not (key.startswith("watch-episode-") or key.startswith("rewatch-episode-")):
            continue  # skip user-series summaries + tracking-stats rows
        eid = (r.get("episode_id") or "").strip()
        sid = (r.get("s_id") or "").strip()
        name = (r.get("series_name") or "").strip()
        gsi = (r.get("gsi") or "").strip()
        date = date_only(r.get("created_at")) or (
            epoch_to_iso(gsi.replace("watch-episode-", "")) if gsi.startswith("watch-episode-") else None)
        episodes.append({
            "series": name, "sId": sid, "epId": eid,
            "season": to_int(r.get("season_number")),
            "episode": to_int(r.get("episode_number")),
            "date": date,
        })
        if eid in ep_reactions and sid in shows:
            react_eps[sid].add(eid)

    for tid, eids in react_eps.items():
        shows[tid]["reactions"] = len(eids)
    return episodes

# ---------------------------------------------------------------- movies
MOVIE_WATCHED_TYPES = {"watch", "rewatch"}

def load_movies(movie_reactions, fav_movies):
    agg = {}  # uuid -> record
    for r in rows("tracking-prod-records.csv"):
        if (r.get("entity_type") or "").strip() != "movie":
            continue
        name = (r.get("movie_name") or "").strip()
        uid = (r.get("uuid") or "").strip()
        if not name:
            continue
        key = uid or name
        m = agg.get(key)
        if not m:
            m = agg[key] = {
                "title": name, "uuid": uid, "year": None, "runtimeMin": None,
                "types": set(), "rewatch": 0, "country": "", "loggedDate": None,
                "reaction": False, "favorite": uid in fav_movies, "poster": None,
                "status": "watchlist",
            }
        t = (r.get("type") or "").strip()
        if t:
            m["types"].add(t)
        if not m["year"]:
            m["year"] = year_of(r.get("release_date"))
        rt = to_int(r.get("runtime"))
        if rt and not m["runtimeMin"]:
            m["runtimeMin"] = round(rt / 60)
        m["rewatch"] = max(m["rewatch"], to_int(r.get("rewatch_count")))
        if r.get("country") and not m["country"]:
            m["country"] = r.get("country").strip()
        d = date_only(r.get("created_at"))
        if d and (not m["loggedDate"] or d < m["loggedDate"]):
            m["loggedDate"] = d

    movies = []
    for m in agg.values():
        watched = bool(m["types"] & MOVIE_WATCHED_TYPES) or m["rewatch"] > 0
        m["status"] = "watched" if watched else "watchlist"
        m["reaction"] = m["uuid"] in movie_reactions
        m.pop("types")
        movies.append(m)
    movies.sort(key=lambda x: x["title"].lower())
    return movies

# ---------------------------------------------------------------- stats
def build_stats(shows, episodes, movies):
    eps_per_year = Counter(e["date"][:4] for e in episodes if e["date"])
    movies_per_year = Counter(str(m["year"]) for m in movies
                              if m["status"] == "watched" and m["year"])
    watched_movies = sum(1 for m in movies if m["status"] == "watched")
    time_spent_min = 0
    for r in rows("user_statistics.csv"):
        time_spent_min = to_int(r.get("time_spent"))
    top_shows = sorted(shows.values(), key=lambda s: -s["epsSeen"])[:12]
    top_addiction = sorted((s for s in shows.values() if s["addiction"]),
                           key=lambda s: -s["addiction"]["monthly"])[:10]
    return {
        "epsPerYear": dict(sorted(eps_per_year.items())),
        "moviesPerYear": dict(sorted(movies_per_year.items())),
        "topShows": [{"name": s["name"], "eps": s["epsSeen"]} for s in top_shows],
        "topAddiction": [{"name": s["name"], "score": s["addiction"]["monthly"]}
                         for s in top_addiction],
        "watchedMovies": watched_movies,
        "watchlistMovies": len(movies) - watched_movies,
        "timeSpentMin": time_spent_min,
    }

# ---------------------------------------------------------------- posters (keyless)
# No API key: we read the PUBLIC TMDB search page (which needs none) to find the
# best-matching title, then pull the poster from the public image CDN. Cached on
# disk so re-runs are cheap and resumable.
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}
IMG = "https://image.tmdb.org/t/p/w342/"
CARD_RE = re.compile(r'<img alt="([^"]*)"[^>]*?/t/p/w\d+_and_h\d+_face/([A-Za-z0-9]+)\.jpg')
DATE_RE = re.compile(r'[A-Z][a-z]+\s+\d{1,2},\s*(\d{4})')

def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")

def norm(s):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^(the|a|an)\s+", "", (s or "").strip().lower()))

def strip_paren(t):
    return re.sub(r"\s*\([^)]*\)\s*$", "", t).strip()

def http_get(url, binary=False, tries=3):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25) as r:
                data = r.read()
            return data if binary else data.decode("utf-8", "replace")
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(0.8 * (i + 1))

def download_file(url, dest):
    with open(dest, "wb") as f:
        f.write(http_get(url, binary=True))

def search_poster(kind, title, year=None):
    """kind = 'tv' | 'movie'. Return best poster file id, or None."""
    q = strip_paren(title)
    html = http_get("https://www.themoviedb.org/search/%s?query=%s"
                    % (kind, urllib.parse.quote(q)))
    matches = list(CARD_RE.finditer(html))
    cands = []
    for i, m in enumerate(matches[:10]):
        # only scan this card's own markup for a year (stop at the next card),
        # otherwise an undated card borrows the following result's release year
        end = matches[i + 1].start() if i + 1 < len(matches) else min(len(html), m.end() + 2500)
        ym = DATE_RE.search(html[m.end():end])
        cands.append((m.group(2), m.group(1), int(ym.group(1)) if ym else None, i))
    if not cands:
        return None
    nq = norm(q)
    def score(c):
        fid, alt, yr, idx = c
        na, s = norm(alt), max(0, 10 - idx)          # rank bonus
        if na == nq: s += 100
        elif nq and (nq in na or na in nq): s += 40
        if year and yr:
            s += 15 if yr == year else 6 if abs(yr - year) <= 1 else 0
        return s
    return max(cands, key=score)[0]

POSTER_CACHE = os.path.join(HERE, ".poster-cache.json")

def poster_key(kind, item):
    if kind == "tv":
        return "s" + item["tvdbId"]
    # slug can be empty (emoji/CJK/punctuation-only titles) and two films can share
    # slug+year, so disambiguate with the movie's unique uuid when present.
    base = f"m-{slug(item['title']) or 'x'}-{item['year'] or 'x'}"
    uid = (item.get("uuid") or "").replace("-", "")[:8]
    return f"{base}-{uid}" if uid else base

def resolve_posters(shows, movies, enabled=True, download=False):
    """Resolve each title to a TMDB poster CDN url (cached). Optionally also download
    the image files locally for a portable, fully-offline folder."""
    hit = {"shows": 0, "movies": 0, "missShows": [], "missMovies": []}
    if not enabled:
        print("  [posters] skipped (--no-posters)")
        return hit
    try:                                              # connectivity check
        http_get(IMG + "9PFonBhy4cQy7Jz20NpMygczOkv.jpg", binary=True)
    except Exception as e:
        print(f"  [posters] TMDB unreachable ({e}) -> building without artwork")
        return hit

    cache = {}
    if os.path.exists(POSTER_CACHE):
        try:
            with open(POSTER_CACHE, encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}
    if download:
        os.makedirs(POSTERS, exist_ok=True)

    def handle(kind, item, name_field, miss_key):
        if download:                                  # already-downloaded → skip the network entirely
            fn = poster_key(kind, item) + ".jpg"
            if os.path.exists(os.path.join(POSTERS, fn)):
                item["poster"] = "posters/" + fn
                return True
        ck = poster_key(kind, item)                   # stable, unique per show/movie (no title collisions)
        if ck in cache:
            fid = cache[ck]
        else:
            try:
                fid = search_poster(kind, item[name_field], item.get("year")) or ""
                if fid:
                    cache[ck] = fid                   # cache hits only; misses retry next run
                time.sleep(0.1)
            except Exception:
                fid = ""                              # transient error: don't cache, retry next run
        if not fid:
            hit[miss_key].append(item[name_field])
            return False
        item["posterUrl"] = IMG + fid + ".jpg"
        if download:
            fn = poster_key(kind, item) + ".jpg"
            dest = os.path.join(POSTERS, fn)
            if not os.path.exists(dest):
                try:
                    download_file(item["posterUrl"], dest)
                except Exception:
                    pass
            if os.path.exists(dest):
                item["poster"] = "posters/" + fn
        return True

    nsh = len(shows)
    for i, s in enumerate(shows.values(), 1):
        if handle("tv", s, "name", "missShows"):
            hit["shows"] += 1
        if i % 40 == 0:
            print(f"    shows {i}/{nsh} ...")
    nmv = len(movies)
    for i, m in enumerate(movies, 1):
        if handle("movie", m, "title", "missMovies"):
            hit["movies"] += 1
        if i % 40 == 0:
            print(f"    movies {i}/{nmv} ...")

    try:
        with open(POSTER_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass
    return hit

# ---------------------------------------------------------------- exports
def csv_write(path, header, rowlist):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rowlist)

def write_exports(model):
    os.makedirs(EXPORTS, exist_ok=True)
    shows, movies, eps = model["shows"], model["movies"], model["episodes"]

    with open(os.path.join(EXPORTS, "full.json"), "w", encoding="utf-8") as f:
        json.dump(model, f, ensure_ascii=False, indent=1)

    def show_status(s):
        return ("watchlist" if s["watchlist"] and s["epsSeen"] == 0 else
                "archived" if s["archived"] else
                "following" if s["followed"] else "watched")

    csv_write(os.path.join(EXPORTS, "shows.csv"),
              ["Title", "TVDB_ID", "EpisodesSeen", "Status", "Favorite", "StarRating", "LastWatched"],
              [[s["name"], s["tvdbId"], s["epsSeen"], show_status(s),
                "yes" if s["favorite"] else "", s["starRating"] or "",
                (s["lastEpisode"] or {}).get("date", "")] for s in shows])

    csv_write(os.path.join(EXPORTS, "episodes.csv"),
              ["Series", "SeriesTVDB", "EpisodeTVDB", "Season", "Episode", "WatchedDate"],
              [[e["series"], e["sId"], e["epId"], e["season"], e["episode"], e["date"] or ""]
               for e in eps])

    # Letterboxd import format
    csv_write(os.path.join(EXPORTS, "letterboxd-movies.csv"),
              ["Title", "Year", "WatchedDate", "Rewatch", "Rating"],
              [[m["title"], m["year"] or "", m["loggedDate"] or "",
                "true" if m["rewatch"] else "", ""]
               for m in movies if m["status"] == "watched"])

    csv_write(os.path.join(EXPORTS, "watchlist.csv"),
              ["Type", "Title", "Year", "ID"],
              [["show", s["name"], "", s["tvdbId"]] for s in shows if s["watchlist"]] +
              [["movie", m["title"], m["year"] or "", m["uuid"]]
               for m in movies if m["status"] == "watchlist"])

    # unified catalog
    csv_write(os.path.join(EXPORTS, "full.csv"),
              ["Type", "Title", "Year", "TVDB_ID", "EpisodesSeen", "RuntimeMin", "Status", "Favorite"],
              [["show", s["name"], "", s["tvdbId"], s["epsSeen"], "", show_status(s),
                "yes" if s["favorite"] else ""] for s in shows] +
              [["movie", m["title"], m["year"] or "", "", "", m["runtimeMin"] or "",
                m["status"], "yes" if m["favorite"] else ""] for m in movies])

USER_README = """TV TIME — PERSONAL ARCHIVE
==========================
Your own offline copy of your TV Time data.

OPEN
----
Double-click  index.html  — opens in your browser, fully offline. Nothing is
uploaded; it keeps working after tvtime.com is gone.

FOLDER
------
  index.html   the viewer (Overview / Shows / Movies / Watchlist / Export)
  data.js      your parsed data
  posters/     artwork (if built with posters)
  exports/     portable files:
                 full.json  letterboxd-movies.csv  shows.csv
                 episodes.csv  watchlist.csv

MIGRATING
---------
  Trakt / Simkl : upload your ORIGINAL TV Time GDPR .zip on their import pages.
  Letterboxd    : use exports/letterboxd-movies.csv.
  Anything else : the CSVs are yours to keep and reuse.
"""

def write_readme(out):
    with open(os.path.join(out, "README.txt"), "w", encoding="utf-8") as f:
        f.write(USER_README)

# ---------------------------------------------------------------- main
def parse_args():
    p = argparse.ArgumentParser(
        description="Build an offline viewer + portable exports from a TV Time GDPR export.")
    p.add_argument("input", nargs="?", default=None,
                   help="path to your TV Time export folder or .zip "
                        "(default: auto-detect ./export, ./gdpr-data, or a *.zip in this folder)")
    p.add_argument("-o", "--out", default=os.path.join(HERE, "output"),
                   help="output folder to generate (default: ./output)")
    p.add_argument("--password", default=None, help="password for an encrypted export .zip")
    p.add_argument("--no-posters", action="store_true",
                   help="don't fetch poster artwork at all")
    p.add_argument("--link-only", action="store_true",
                   help="resolve poster URLs but don't download the images "
                        "(smaller output, but posters then need internet to view)")
    return p.parse_args()

def autodetect():
    for name in ("export", "gdpr-data", "gdpr_data"):
        d = os.path.join(HERE, name)
        if os.path.isdir(d) and find_src(d):
            return d
    zips = [f for f in os.listdir(HERE) if f.lower().endswith(".zip")]
    if len(zips) == 1:
        return os.path.join(HERE, zips[0])
    return None

def main():
    global SRC, OUT, POSTERS, EXPORTS, POSTERS_ON
    args = parse_args()
    POSTERS_ON = not args.no_posters

    given = args.input or autodetect()
    if not given:
        sys.exit("error: no export given and none auto-detected.\n"
                 "  usage: python build.py <path-to-export-folder-or-zip>")
    SRC = resolve_input(given, args.password)
    OUT = os.path.abspath(args.out)
    POSTERS = os.path.join(OUT, "posters")
    EXPORTS = os.path.join(OUT, "exports")

    print(f"Source : {SRC}")
    print(f"Output : {OUT}")
    os.makedirs(OUT, exist_ok=True)

    if os.path.isfile(APP_TEMPLATE):
        shutil.copyfile(APP_TEMPLATE, os.path.join(OUT, "index.html"))
    else:
        print(f"  warning: app template not found at {APP_TEMPLATE}; index.html not copied")

    movie_reactions, ep_reactions = load_reactions()
    fav_series, fav_movies = load_lists()
    shows_map = load_shows(ep_reactions, fav_series)
    episodes = load_episodes(shows_map, ep_reactions)
    movies = load_movies(movie_reactions, fav_movies)
    shows = sorted(shows_map.values(), key=lambda s: -s["epsSeen"])

    print(f"Parsed : {len(shows)} shows, {len(movies)} movies, {len(episodes)} episode check-ins")

    hit = resolve_posters(shows_map, movies, enabled=POSTERS_ON, download=not args.link_only)
    if POSTERS_ON:
        verb = "matched" if args.link_only else "downloaded"
        print(f"Posters ({verb}): shows {hit['shows']}/{len(shows)}, movies {hit['movies']}/{len(movies)}")
        if hit["missShows"]:
            print(f"  missed shows ({len(hit['missShows'])}): {', '.join(hit['missShows'][:15])}"
                  + (" ..." if len(hit['missShows']) > 15 else ""))
        if hit["missMovies"]:
            print(f"  missed movies ({len(hit['missMovies'])}): {', '.join(hit['missMovies'][:15])}"
                  + (" ..." if len(hit['missMovies']) > 15 else ""))

    stats = build_stats(shows_map, episodes, movies)
    generated = os.environ.get("BUILD_DATE") or datetime.now().strftime("%Y-%m-%d")
    model = {
        "meta": {
            "generated": generated,
            "counts": {"shows": len(shows), "movies": len(movies),
                       "episodes": len(episodes),
                       "following": sum(1 for s in shows if s["followed"] and not s["archived"]),
                       "watchlistShows": sum(1 for s in shows if s["watchlist"]),
                       "hours": round(stats["timeSpentMin"] / 60)},
            "postersOn": bool(hit["shows"] or hit["movies"]),
        },
        "shows": shows,
        "movies": movies,
        "episodes": episodes,
        "stats": stats,
    }

    with open(os.path.join(OUT, "data.js"), "w", encoding="utf-8") as f:
        f.write("window.TVTIME = ")
        json.dump(model, f, ensure_ascii=False)
        f.write(";\n")
    write_exports(model)
    write_readme(OUT)
    print("Wrote  : index.html + data.js + exports/ (6 files) + README.txt")
    print(f"\nDone. Open this in your browser:\n  {os.path.join(OUT, 'index.html')}")

if __name__ == "__main__":
    main()
