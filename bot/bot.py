"""TAMO Threads bulk test bot, 16 Dec 2026 - 15 Jan 2027 (owner brief 16 Dec). Runs on GitHub Actions only, never on the laptop.

    python bot/bot.py tick       post when a slot is due (07:00-21:00 WIB, spread), then flag comments unanswered after 75 min
    python bot/bot.py auto       what the hourly heartbeat push runs: tick, plus score after 21:00 and the summary on Monday
    python bot/bot.py score      nightly: metrics of every test post; on every 5th test day re-rank concepts/hooks -> test/weights.json
    python bot/bot.py summary    weekly results -> test/summary_latest.md (the private repo turns it into an email)
    python bot/bot.py probe      read-only check of the Threads API, the comment reader and insights
    python bot/bot.py alerttest  exits 1 on purpose (checks that the failure email reaches the owner)
    python bot/bot.py --test     offline self-test

Exit code 1 = something needs a human (2 failed posts in a row, a complaint, a held lead, the queue running dry). GitHub emails the
owner on every failed run, so the job fails on purpose for those. State lives in test/state.json and is committed after every run.
Public repo: logs never print comment text or tokens, only ids, counts and permalinks.
"""
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FEED, TEST = ROOT / "feed.json", ROOT / "test"
STATE, BOARD, WEIGHTS = TEST / "state.json", TEST / "scoreboard.json", TEST / "weights.json"
WIB = timezone(timedelta(hours=7))
G = "https://graph.threads.com/v1.0"
ME_NAME = "tamo.venue"
CONCEPTS = ["kontrol", "pilih_venue", "budget", "dua_pilihan", "hari_h", "vendor", "faq_wa", "kunci_harga"]
DEBATE = "debat"  # owner 1 Jan 2027: debate posts run in their own lane (config.test.debat), on top of the plan's posts
CONTROL = "kontrol"  # the proven copyable-message format: the baseline arm, never cut
sys.path.insert(0, str(HERE))
import reply_gate as RG  # noqa: E402

now = lambda: datetime.now(WIB)
ts = lambda s: datetime.fromisoformat(s.replace("+0000", "+00:00")).astimezone(WIB)
first_line = lambda s: (s or "").split("\n")[0].strip()
log = lambda *a: print(*a, flush=True)


def api(path, method="GET", **q):
    q["access_token"] = os.environ["THREADS_ACCESS_TOKEN"]
    url, data = f"{G}/{path}", None
    if method == "POST": data = urllib.parse.urlencode(q).encode()
    else: url += "?" + urllib.parse.urlencode(q)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method), timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:  # never echo the URL: it carries the token
        raise RuntimeError(f"HTTP {e.code} on {path.split('?')[0]}: {e.read()[:300].decode('utf-8', 'replace')}") from None


def load(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(p, obj):
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def cfg_of(feed):
    c = dict(per_day=7, start="2026-12-16", end="2027-01-15", min_gap_min=75, last_post="21:30", paused=False)
    c.update(feed.get("config", {}).get("test") or {})
    c["paused"] = bool(c["paused"] or feed.get("config", {}).get("paused"))  # PLAYBOOK section 4 kill switch sets config.paused
    return c


# LEADS PLAN (owner 27 Dec 2026: 300 views, "a text they can copy instead of a pdf"): when a post passes OFFER_VIEWS, TAMO adds ONE
# reply with a short message to copy into WhatsApp. It carries Ref: TV-TH because pasting over the bio link's ready-made text would
# lose the code, and TV-TH chats are the score. At most one a day, one per post, never a link, wording rotates.
OFFER_VIEWS, OFFER_MAX_AGE_D = 300, 7
OFFER_MARK = "Ref: TV-TH"
_COPY = '"Halo TAMO, saya mau lihat tempatnya.\nAcara:\nBulan:\nJumlah tamu:\nRef: TV-TH"'
OFFERS = ["Lagi cari venue di Surabaya? Salin ini, isi, lalu kirim ke WA di link bio:\n\n" + _COPY,
          "Venue-nya belum ketemu? Boleh lihat TAMO dulu, di Citraland, Surabaya Barat. Salin dan kirim ke WA di link bio:\n\n" + _COPY,
          "Masih membandingkan gedung di Surabaya? Di TAMO bebas bawa vendor sendiri, tanpa corkage fee. Salin ke WA di link bio:\n\n" + _COPY]


def slot_minutes(n, slots=None):
    """config.test.slots ("HH:MM" WIB) when set, else n posts spread evenly 07:00-21:00 WIB."""
    if slots: return sorted(int(x[:2]) * 60 + int(x[3:]) for x in slots)[:n]
    return [420 + round(i * 840 / (n - 1)) for i in range(n)] if n > 1 else [720]


def due_count(t, n, slots=None):
    return sum(1 for m in slot_minutes(n, slots) if m <= t.hour * 60 + t.minute)


def publish(text, image=None, images=None, reply_to=None, tag=None):
    me = os.environ["THREADS_USER_ID"]
    if images and len(images) >= 2:
        kids = [api(f"{me}/threads", "POST", media_type="IMAGE", image_url=u, is_carousel_item="true")["id"] for u in images[:20]]
        for k in kids: wait(k)
        media = dict(media_type="CAROUSEL", children=",".join(kids))
    else:
        media = dict(media_type="IMAGE", image_url=image) if image else dict(media_type="TEXT")
    extra = dict(reply_to_id=reply_to) if reply_to else {}
    if tag: extra["topic_tag"] = tag
    cid = api(f"{me}/threads", "POST", text=text, **media, **extra)["id"]
    wait(cid)
    pid = api(f"{me}/threads_publish", "POST", creation_id=cid)["id"]
    info = api(pid, fields="permalink,timestamp")
    return pid, info.get("permalink", ""), info.get("timestamp", "")


def wait(cid):
    for _ in range(40):
        s = api(cid, fields="status,error_message")
        if s.get("status") == "FINISHED": return
        if s.get("status") in ("ERROR", "EXPIRED"): raise RuntimeError(f"container {s.get('status')}: {s.get('error_message')}")
        time.sleep(3)
    raise RuntimeError("container never finished")


def lane_open(c, today):
    """The debate lane runs only between its own dates; absent config = the bot behaves exactly as before."""
    d = c.get("debat") or {}
    return bool(d.get("slots")) and not d.get("paused") and d["start"] <= today <= d["end"]


def next_lane(c, posts_today, t):
    """(is_debate, note) for the lane whose unfilled slot is oldest, or (None, note) when every due slot is filled."""
    today, mins = t.date().isoformat(), t.hour * 60 + t.minute
    done = lambda deb: sum(1 for p in posts_today if (p.get("concept") == DEBATE) == deb)
    lanes = [(False, slot_minutes(int(c["per_day"]), c.get("slots")))]
    if lane_open(c, today): lanes.append((True, slot_minutes(len(c["debat"]["slots"]), c["debat"]["slots"])))
    waiting = [(m[done(deb)], deb) for deb, m in lanes if done(deb) < len(m) and m[done(deb)] <= mins]
    note = ", ".join(f"{'debate' if deb else 'plan'} {done(deb)}/{sum(x <= mins for x in m)}" for deb, m in lanes)
    return (min(waiting)[1] if waiting else None), note


def pick(queue, posted, recent_first, today, debate=False):
    """Oldest due entry of this lane not yet posted: dated today or yesterday (a missed slot is caught up once, never older backlog)."""
    queue = [e for e in queue if (e.get("concept") == DEBATE) == debate]
    lo = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    for e in sorted((e for e in queue if not e.get("guide") and lo <= str(e.get("for_date") or "") <= today), key=lambda e: e["for_date"]):
        if e.get("concept") == "kunci_harga" and e["for_date"] != today: continue  # "besok naik 10%" must never go out a day late
        if e["slug"] not in posted and first_line(e["text"]) not in recent_first: return e
    return None


def post_step(feed, st, alerts):
    c, t = cfg_of(feed), now()
    today = t.date().isoformat()
    if c["paused"] or not (c["start"] <= today <= c["end"]): return log("post: test paused or outside its dates")
    mine_today = [p for p in st["posts"].values() if p["at"][:10] == today]
    debate, note = next_lane(c, mine_today, t)
    if debate is None: return log(f"post: due slots done ({note})")
    if t.strftime("%H:%M") > c["last_post"]: return log("post: past the last posting time, the missed slot is dropped")
    recent = api(f"{os.environ['THREADS_USER_ID']}/threads", fields="id,timestamp,text", limit=50).get("data", [])
    on_profile = sum(1 for p in recent if ts(p["timestamp"]).date().isoformat() == today)  # Instagram mirror posts count too
    if lane_open(c, today): c.update({k: c["debat"][k] for k in ("profile_cap", "min_gap_min") if k in c["debat"]})  # wider limits end with the lane
    cap = int(c.get("profile_cap") or c["per_day"])  # mirrors and staff posts count here, so the cap must sit above per_day
    if on_profile >= cap: return log(f"post: {on_profile} posts on the profile today, profile cap {cap} reached")
    if recent:
        gap = (t - ts(recent[0]["timestamp"])).total_seconds() / 60
        if gap < c["min_gap_min"]: return log(f"post: last post {gap:.0f} min ago, waiting (min gap {c['min_gap_min']})")
    bad = [s for s, d in st.get("debate_failed", {}).items() if d == today]  # one broken debate card never blocks the other posts
    e = None if debate and len(bad) >= 2 else pick(feed["queue"], {**st["posts"], **dict.fromkeys(bad)}, {first_line(p.get("text")) for p in recent}, today, debate)
    if not e and debate:  # an empty debate lane never blocks the plan's own posts and never emails the owner
        log(f"post: no debate entry left for {today}")
        rest = [p for p in mine_today if p.get("concept") != DEBATE]
        if next_lane(dict(c, debat=None), rest, t)[0] is None: return
        debate, e = False, pick(feed["queue"], st["posts"], {first_line(p.get("text")) for p in recent}, today)
    if not e:
        st["fails"] += 1; st["last_error"] = f"{t:%Y-%m-%d %H:%M} queue has no entry for {today}"
        log(f"post: FAILED, queue empty for {today} (fail {st['fails']} in a row)")
    else:
        try:
            pid, link, when = publish(e["text"], e.get("image"), e.get("images"), tag=e.get("topic_tag") or (feed["config"].get("topic_tags") or {}).get("default"))
            st["posts"][e["slug"]] = dict(id=pid, at=t.strftime("%Y-%m-%d %H:%M"), permalink=link, concept=e.get("concept"), hook=e.get("hook"), **({"style": e["style"]} if e.get("style") else {}), first=first_line(e["text"])[:90])
            st["fails"], st["last_error"] = 0, ""
            return log(f"post: published {e['slug']} -> {link}")
        except Exception as x:
            if debate: st.setdefault("debate_failed", {})[e["slug"]] = today
            st["fails"] += 1; st["last_error"] = f"{t:%Y-%m-%d %H:%M} {e['slug']}: {x}"[:400]
            log(f"post: FAILED {e['slug']} (fail {st['fails']} in a row): {str(x)[:200]}")
    if st["fails"] >= 2: alerts.append(f"Posting failed {st['fails']} runs in a row. Last error: {st['last_error']}")


# ---------------- one WhatsApp offer under a hit ----------------
def offer_candidates(posts, t):
    """Live posts young enough for an offer that have none yet, newest first; [] when one already went out today.
    Types whose own text already says "WA di link bio" never get a second WhatsApp line."""
    today = t.strftime("%Y-%m-%d")
    if any(str(p.get("offer_at", ""))[:10] == today for p in posts.values()): return []
    age = lambda p: (t.replace(tzinfo=None) - datetime.strptime(p["at"], "%Y-%m-%d %H:%M")).total_seconds() / 86400
    return sorted((s for s, p in posts.items() if not p.get("offer_at") and age(p) <= OFFER_MAX_AGE_D
                   and p.get("concept") not in ("pilih_venue", "kunci_harga", "faq_wa", DEBATE)), key=lambda s: posts[s]["at"], reverse=True)


def offer_step(feed, st):
    c, t = cfg_of(feed), now()
    if c["paused"] or not c.get("offer_on_hits") or not (c["start"] <= t.date().isoformat() <= c["end"]): return
    if not 8 <= t.hour < 21: return
    best = None
    for slug in offer_candidates(st["posts"], t):
        try: v = {x["name"]: x["values"][0]["value"] for x in api(f"{st['posts'][slug]['id']}/insights", metric="views")["data"]}.get("views", 0)
        except Exception as x: log(f"offer: no views for {slug}: {str(x)[:120]}"); continue  # one deleted post never blocks the rest
        if v >= OFFER_VIEWS and (best is None or v > best[1]): best = (slug, v)
    if not best: return log("offer: no new post over the line")
    p, n = st["posts"][best[0]], sum(1 for x in st["posts"].values() if x.get("offer_at"))
    convo = api(f"{p['id']}/conversation", fields="id,username,text", limit=100).get("data", [])
    if any(x.get("username") == ME_NAME and any(k in (x.get("text") or "") for k in (OFFER_MARK, "TEMPLATE")) for x in convo):  # live check: state can lag a run behind
        p["offer_at"] = p["at"]; return log(f"offer: {best[0]} already carries one")
    # stamped BEFORE publishing: a crash after Threads accepted the reply must never send the same offer twice
    p["offer_at"], p["offer_views"] = t.strftime("%Y-%m-%d %H:%M"), best[1]
    pid, link, _ = publish(OFFERS[n % len(OFFERS)], reply_to=p["id"])
    p["offer_link"] = link
    log(f"offer: added under {best[0]} at {best[1]} views -> {link}")


def offer_safe(feed, st, alerts):
    try: offer_step(feed, st)
    except Exception as x:
        log(f"offer: FAILED: {str(x)[:200]}"); alerts.append(f"The WhatsApp offer under a post over {OFFER_VIEWS} views failed: {str(x)[:200]}")  # an offer never blocks posting or the comment watch


# ---------------- comment watchdog ----------------
# Replies are written by the Claude cloud comment pass (hourly 08:05-21:05 WIB, trigger trig_01PL6sM2RmGVXW9G5Xsxwbt3): GitHub's
# free model API stopped answering (16 Dec: every call returns a bare "OK"). This bot only checks the owner's 60-minute rule and
# emails when a real comment is still unanswered 75 minutes after it arrived (night comments count from 08:05 WIB).
def overdue(comment_at, t, grace_min=75):
    """The cloud comment pass runs hourly 08:05-21:05 WIB, so a comment made 21:05-08:05 is counted from 08:05."""
    open_at = lambda d: datetime(d.year, d.month, d.day, 8, 5, tzinfo=WIB)
    if comment_at.hour * 60 + comment_at.minute > 21 * 60 + 5: start = open_at(comment_at + timedelta(days=1))
    elif comment_at.hour * 60 + comment_at.minute < 8 * 60 + 5: start = open_at(comment_at)
    else: start = comment_at
    return (t - start).total_seconds() > grace_min * 60


def watch_step(feed, st, alerts):
    me, t = os.environ["THREADS_USER_ID"], now()
    posts = [p for p in api(f"{me}/threads", fields="id,timestamp,permalink", limit=40).get("data", []) if (t - ts(p["timestamp"])).days < 3]
    late, seen = 0, 0
    debate_ids = {x["id"] for x in st["posts"].values() if x.get("concept") == DEBATE}
    for p in posts:
        convo = api(f"{p['id']}/conversation", fields="id,text,username,timestamp,replied_to", limit=100, reverse="false").get("data", [])
        answered = {(c.get("replied_to") or {}).get("id") for c in convo if c.get("username") == ME_NAME}
        talked = {c.get("username") for c in convo if c.get("username") != ME_NAME and c["id"] in answered}
        for c in convo:
            if c.get("username") == ME_NAME: continue
            seen += 1
            cid, text = c["id"], c.get("text") or ""
            if cid in answered:
                if cid in st["late"] and "answered" not in st["late"][cid]: st["late"][cid] += f"; answered by {t:%H:%M}"
                continue
            kind, _ = RG.classify(text)
            if kind == "IGNORE" or (c.get("username") in talked and "?" not in text) or cid in st["late"]: continue
            if p["id"] in debate_ids:  # opinions are the point there: only a question, a lead or a possible complaint is worth an email
                kind, _ = RG.classify_opinion(text)
                if kind == "SAFE" and "?" not in text and not re.search(RG.SAFE_Q, text.lower()): continue
            if overdue(ts(c["timestamp"]), t):
                st["late"][cid] = f"{t:%Y-%m-%d %H:%M} unanswered ({kind})"; late += 1
                alerts.append(f"A {kind} comment is unanswered after 75 min: {p['permalink']}")
    log(f"watch: {seen} comments from people on {len(posts)} recent posts, {late} newly overdue")


# ---------------- scoring ----------------
def measure(st):
    t, board = now(), load(BOARD, {})
    for slug, p in st["posts"].items():
        age_h = (t - datetime.strptime(p["at"], "%Y-%m-%d %H:%M").replace(tzinfo=WIB)).total_seconds() / 3600
        if age_h < 12 or (slug in board and board[slug].get("age_h", 0) >= 72): continue
        try:
            m = {x["name"]: x["values"][0]["value"] for x in api(f"{p['id']}/insights", metric="views,likes,replies,reposts,quotes,shares")["data"]}
            convo = api(f"{p['id']}/conversation", fields="id,username", limit=100).get("data", [])
        except Exception as x: log(f"score: {slug} not measured: {str(x)[:120]}"); continue  # a deleted post never kills the scoring
        m["others"] = sum(1 for c in convo if c.get("username") != ME_NAME)  # replies from people, not TAMO's own
        board[slug] = dict(p, **m, age_h=round(age_h), measured=t.strftime("%Y-%m-%d %H:%M"))
    save(BOARD, board)
    return board


def rpv(rows):
    v = sum(r.get("views", 0) for r in rows)
    return (1000 * sum(r.get("others", 0) for r in rows) / v if v else 0.0,
            1000 * sum(r.get("shares", 0) + r.get("reposts", 0) + r.get("quotes", 0) for r in rows) / v if v else 0.0, v)


def rank(board, weights, today):
    """Owner rule: rank concepts and hooks by replies per view over the last 5 days, cut the bottom half, double the winners.
    Ties (most posts get 0 replies) break on shares+reposts per view, then views. Groups with < 3 measured posts are not judged."""
    lo = (date.fromisoformat(today) - timedelta(days=5)).isoformat()
    rows = [r for r in board.values() if r["at"][:10] >= lo and r.get("age_h", 0) >= 20]
    change = {"date": today, "posts": len(rows)}
    for dim in ("concept", "hook"):
        groups = {}
        for r in rows: groups.setdefault(r.get(dim) or "?", []).append(r)
        scored = sorted(((k, rpv(g), len(g)) for k, g in groups.items() if len(g) >= 3 and k != "?"), key=lambda x: x[1], reverse=True)
        w = weights.setdefault(dim + "s", {})
        half = len(scored) // 2
        for i, (k, s, n) in enumerate(scored):
            if i < len(scored) - half: w[k] = min(4, max(1, w.get(k, 1)) * 2)  # winners doubled (cap 4 = 4x share)
            elif not (dim == "concept" and k == CONTROL): w[k] = 0  # bottom half cut; the control arm stays as the baseline
        change[dim] = [dict(name=k, replies_per_1k=round(s[0], 2), shares_per_1k=round(s[1], 2), views=s[2], posts=n, weight=w.get(k)) for k, s, n in scored]
    weights.setdefault("history", []).append(change)
    weights["updated"] = today
    return change


def debate_verdict(board, cfg, today):
    """Owner 1 Jan 2027: pass = median views >= 120 OR >= 3 replies per post from other people, over the lane's posts.
    None until the day after the lane ends and unless at least 8 posts are 24 h old."""
    d = cfg.get("debat") or {}
    if not d.get("end") or today <= d["end"]: return None
    rows = [r for r in board.values() if r.get("concept") == DEBATE and r["at"][:10] >= d["start"] and r.get("age_h", 0) >= 24]
    if len(rows) < 8: return dict(passed=None, posts=len(rows))
    med = lambda v: sorted(v)[len(v) // 2] if len(v) % 2 else sum(sorted(v)[len(v) // 2 - 1:len(v) // 2 + 1]) / 2
    views, others = med([r.get("views", 0) for r in rows]), sum(r.get("others", 0) for r in rows)
    plan = [r.get("views", 0) for r in board.values() if r.get("concept") == CONTROL and d["start"] <= r["at"][:10] <= d["end"]]
    styles = {}
    for r in rows: styles.setdefault(r.get("style") or "?", []).append(r)
    return dict(passed=views >= 120 or others / len(rows) >= 3, posts=len(rows), median_views=views, replies=others,
                how_to_median=med(plan) if plan else None,
                styles={k: dict(posts=len(v), median_views=med([r.get("views", 0) for r in v]), replies=sum(r.get("others", 0) for r in v)) for k, v in styles.items()})


def score_step(feed, st, alerts):
    board = measure(st)
    v = debate_verdict(board, cfg_of(feed), now().date().isoformat())
    if v and not st.get("debate_verdict"):
        st["debate_verdict"] = v
        if v["passed"] is None: alerts.append(f"Debate test ended early: only {v['posts']} posts measured, so there is no verdict. No more debate posts go out until Michael decides.")
        else: alerts.append(f"Debate test finished: {'PASSED' if v['passed'] else 'did not pass'}. {v['posts']} posts, median {v['median_views']:g} views (how-to posts {v['how_to_median']}), {v['replies']} replies from people. No more debate posts go out until Michael decides.")
    c, today = cfg_of(feed), now().date().isoformat()
    day_n = (date.fromisoformat(today) - date.fromisoformat(c["start"])).days
    weights = load(WEIGHTS, {"concepts": {k: 1 for k in CONCEPTS}, "hooks": {}, "history": []})
    if c.get("rerank", True) and day_n > 0 and day_n % 5 == 0 and weights.get("updated") != today:  # leads plan: rerank off, all-zero replies ranked noise
        ch = rank(board, weights, today)
        save(WEIGHTS, weights)
        log(f"score: re-ranked on test day {day_n}: {json.dumps(ch, ensure_ascii=False)[:600]}")
    # queue watchdog: the cloud writer fills the queue nightly; if it is down, warn while there is still a buffer
    for k in (1, 2):
        d = (date.fromisoformat(today) + timedelta(days=k)).isoformat()
        n = sum(1 for e in feed["queue"] if e.get("for_date") == d and not e.get("guide") and e.get("concept") != DEBATE)
        if d <= c["end"] and n < int(c["per_day"]):
            alerts.append(f"Queue low: {n}/{c['per_day']} posts written for {d}. The nightly writer may be down.")
            break
    log(f"score: {len(board)} posts measured, test day {day_n}")


def summary_step(feed, st, alerts):
    board, t = measure(st), now()
    lo = (t.date() - timedelta(days=7)).isoformat()
    rows = [r for r in board.values() if r["at"][:10] >= lo and r.get("views", 0) >= 30]
    key = lambda r: (r.get("others", 0) / max(1, r["views"]), r["views"])
    top, worst = sorted(rows, key=key, reverse=True)[:3], sorted(rows, key=key)[:3]
    line = lambda r: f"- {r.get('others', 0)} replies / {r['views']} views ({r.get('concept')}, {r.get('hook')}): {r['first'][:70]} {r['permalink']}"
    weights = load(WEIGHTS, {})
    changes = [h for h in weights.get("history", []) if h["date"] >= lo]
    posts_week = [p for p in st["posts"].values() if p["at"][:10] >= lo]
    late = [v for v in st["late"].values() if v[:10] >= lo]
    views = sum(r["views"] for r in rows); others = sum(r.get("others", 0) for r in rows)
    med = lambda v: sorted(v)[len(v) // 2] if len(v) % 2 else sum(sorted(v)[len(v) // 2 - 1:len(v) // 2 + 1]) / 2
    groups = {}
    for r in board.values():
        if r["at"][:10] >= lo: groups.setdefault(r.get("concept") or "untagged", []).append(r.get("views", 0))
    offers = [p for p in posts_week if p.get("offer_link")]
    out = [f"# TAMO Threads test, week to {t:%d %b %Y}", "",
           f"Posts: {len(posts_week)} (target {7 * int(cfg_of(feed)['per_day'])}). Views on measured posts: {views}. Replies from people: {others} ({1000 * others / max(1, views):.1f} per 1,000 views).",
           f"Comments that waited over 75 min for a reply: {len(late)}" + (f" ({sum('answered' in v for v in late)} answered later)" if late else ""), "",
           "THE SCORE IS TV-TH CHATS: they are on the staff chat log, not here. Views only explain them.",
           "Median views by type: " + (", ".join(f"{k} {med(v):g} ({len(v)} posts)" for k, v in sorted(groups.items(), key=lambda x: -med(x[1]))) or "none"),
           f"WhatsApp offers added under posts over {OFFER_VIEWS} views: {len(offers)}", "",
           "Top 3 (replies per view):", *map(line, top), "", "Worst 3:", *map(line, worst), "", "What changed:"]
    for h in changes:
        for dim in ("concept", "hook"):
            for g in h.get(dim, []):
                out.append(f"- {h['date']} {dim} {g['name']}: {g['replies_per_1k']} replies/1k views over {g['posts']} posts -> weight {g['weight']}")
    if not changes: out.append("- Mix is fixed by the leads plan until 31 Jan." if not cfg_of(feed).get("rerank", True) else "- No re-rank this week (next one every 5 test days).")
    (TEST / "summary_latest.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    log("\n".join(out[:4]))


def main(cmd):
    TEST.mkdir(exist_ok=True)
    feed = load(FEED, {})
    st = load(STATE, {})
    for k, v in (("posts", {}), ("late", {}), ("fails", 0), ("last_error", "")): st.setdefault(k, v)
    alerts = []
    try:
        if cmd == "tick":
            try: post_step(feed, st, alerts)
            except Exception as x:  # API down, bad JSON, ...: counts as a failed post run
                st["fails"] += 1; st["last_error"] = f"{now():%Y-%m-%d %H:%M} {x}"[:400]; log(f"post: FAILED: {str(x)[:200]}")
                if st["fails"] >= 2: alerts.append(f"Posting failed {st['fails']} runs in a row: {st['last_error']}")
            offer_safe(feed, st, alerts)
            watch_step(feed, st, alerts)
        elif cmd == "auto":  # push-triggered by the hourly Claude comment pass heartbeat (GitHub's own cron never fired, 16 Dec)
            try: post_step(feed, st, alerts)
            except Exception as x:
                st["fails"] += 1; st["last_error"] = f"{now():%Y-%m-%d %H:%M} {x}"[:400]; log(f"post: FAILED: {str(x)[:200]}")
                if st["fails"] >= 2: alerts.append(f"Posting failed {st['fails']} runs in a row: {st['last_error']}")
            offer_safe(feed, st, alerts)
            watch_step(feed, st, alerts)
            t = now()
            if t.hour >= 21 and st.get("scored") != t.date().isoformat(): score_step(feed, st, alerts); st["scored"] = t.date().isoformat()
            if t.weekday() == 0 and t.hour >= 7 and st.get("summarised") != t.date().isoformat(): summary_step(feed, st, alerts); st["summarised"] = t.date().isoformat()
        elif cmd == "score": score_step(feed, st, alerts)
        elif cmd == "summary": summary_step(feed, st, alerts)
        elif cmd == "probe":  # read-only check of every dependency: Threads API, conversations, insights, the reply model
            me = os.environ["THREADS_USER_ID"]
            r = api(f"{me}/threads", fields="id,timestamp", limit=3)["data"]
            log(f"probe: threads api ok, latest post {r[0]['timestamp']}")
            log(f"probe: conversation ok ({len(api(r[0]['id'] + '/conversation', fields='id', limit=5).get('data', []))} replies on latest)")
            log(f"probe: insights ok ({len(api(r[0]['id'] + '/insights', metric='views')['data'])} metric)")
        elif cmd == "alerttest": alerts.append("Test alert (owner check, 16 Dec): if you got this email, alerts work.")
        else: sys.exit(__doc__)
    finally:
        st["last_run"] = f"{now():%Y-%m-%d %H:%M} {cmd}"
        save(STATE, st)
    if alerts:
        st.setdefault("alerts", []).extend(f"{now():%Y-%m-%d %H:%M} {a}" for a in alerts)
        save(STATE, st)
        print("::error title=TAMO Threads needs a human::" + " | ".join(alerts)[:900])
        sys.exit(1)


def test():
    assert slot_minutes(7) == [420, 560, 700, 840, 980, 1120, 1260]  # 07:00 09:20 11:40 14:00 16:20 18:40 21:00
    at = lambda h, m: datetime(2026, 12, 16, h, m, tzinfo=WIB)
    three = ["10:00", "13:00", "17:00"]
    assert slot_minutes(3, three) == [600, 780, 1020] and [due_count(at(h, 5), 3, three) for h in (9, 10, 13, 17, 21)] == [0, 1, 2, 3, 3]
    ps = {"old": dict(at="2026-12-01 10:00"), "a": dict(at="2026-12-15 10:00"), "b": dict(at="2026-12-16 10:00")}
    assert offer_candidates(ps, at(12, 0)) == ["b", "a"]                                    # newest first, never older than 7 days
    assert offer_candidates(dict(ps, a=dict(ps["a"], offer_at="2026-12-15 12:00")), at(12, 0)) == ["b"]   # one offer per post
    assert offer_candidates(dict(ps, a=dict(ps["a"], offer_at="2026-12-16 09:00")), at(12, 0)) == []      # one offer per day
    assert offer_candidates(dict(ps, b=dict(ps["b"], concept="pilih_venue")), at(12, 0)) == ["a"]            # never a second WA line
    # debate lane (owner 1 Jan 2027)
    cfg = dict(per_day=3, slots=three, debat=dict(slots=["08:00", "12:00", "15:00", "19:00"], start="2026-12-16", end="2026-12-17"))
    P, D = dict(concept="kontrol"), dict(concept=DEBATE)
    assert next_lane(cfg, [], at(8, 6))[0] is True and next_lane(cfg, [D], at(9, 6))[0] is None and next_lane(cfg, [D], at(10, 6))[0] is False
    assert next_lane(cfg, [D, P], at(14, 6))[0] is True and next_lane(cfg, [D, P, D], at(14, 6))[0] is False   # oldest unfilled slot first
    assert next_lane(dict(cfg, debat=None), [], at(9, 0))[0] is None and next_lane(dict(cfg, debat=None), [], at(10, 0))[0] is False
    assert not lane_open(cfg, "2026-12-18") and not lane_open(dict(cfg, debat=dict(cfg["debat"], paused=True)), "2026-12-16")
    mix = [dict(slug="d", text="D", for_date="2026-12-16", concept=DEBATE), dict(slug="p", text="P", for_date="2026-12-16", concept="kontrol")]
    assert pick(mix, {}, set(), "2026-12-16")["slug"] == "p" and pick(mix, {}, set(), "2026-12-16", True)["slug"] == "d"
    assert offer_candidates(dict(ps, b=dict(ps["b"], concept=DEBATE)), at(12, 0)) == ["a"]
    bd = {f"d{i}": dict(at="2026-12-16 10:00", age_h=30, concept=DEBATE, style="sikap", views=50, others=o) for i, o in enumerate([4, 4, 4, 4, 2, 2, 2, 2])}
    assert debate_verdict(bd, cfg, "2026-12-17") is None and debate_verdict(bd, cfg, "2026-12-18")["passed"]
    assert debate_verdict({}, cfg, "2026-12-18")["passed"] is None
    assert not debate_verdict({k: dict(v, others=0) for k, v in bd.items()}, cfg, "2026-12-18")["passed"]
    lk = [dict(slug="k", text="K", for_date="2026-12-15", concept="kunci_harga"), dict(slug="n", text="N", for_date="2026-12-16")]
    assert pick(lk, {}, set(), "2026-12-16")["slug"] == "n" and pick(lk, {}, set(), "2026-12-15")["slug"] == "k"   # price lock never a day late
    assert cfg_of({"config": {"paused": True, "test": {"paused": False}}})["paused"] and not cfg_of({"config": {"test": {}}})["paused"]  # kill switch
    assert OFFER_VIEWS == 300 and all(OFFER_MARK in o and "link bio" in o for o in OFFERS)
    assert all(not RG.check(o) for o in OFFERS), [RG.check(o) for o in OFFERS]              # every offer passes the reply gate
    assert due_count(at(6, 59), 7) == 0 and due_count(at(7, 0), 7) == 1 and due_count(at(21, 5), 7) == 7
    q = [dict(slug="a", text="A\nx", for_date="2026-12-14"), dict(slug="b", text="B\nx", for_date="2026-12-15"),
         dict(slug="c", text="C\nx", for_date="2026-12-16"), dict(slug="g", text="G", for_date="2026-12-16", guide=True)]
    assert pick(q, {}, set(), "2026-12-16")["slug"] == "b"           # yesterday's missed post first, older backlog never
    assert pick(q, {"b": {}}, set(), "2026-12-16")["slug"] == "c"
    assert pick(q, {"b": {}}, {"C"}, "2026-12-16") is None            # already on the profile (first line) -> not again
    w = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=WIB)
    assert not overdue(w(16, 10, 0), w(16, 11, 0)) and overdue(w(16, 10, 0), w(16, 11, 20))     # day: 75 min from the comment
    assert not overdue(w(16, 2, 0), w(16, 9, 0)) and overdue(w(16, 2, 0), w(16, 9, 30))         # night: counted from 08:05
    assert not overdue(w(15, 22, 0), w(16, 7, 0)) and overdue(w(15, 22, 0), w(16, 9, 30))
    b = {f"p{i}": dict(at="2026-12-19 10:00", age_h=48, concept=c, hook="h", views=100, others=o, shares=0, reposts=0, quotes=0)
         for i, (c, o) in enumerate([("budget", 3), ("budget", 2), ("budget", 1), ("faq_wa", 0), ("faq_wa", 0), ("faq_wa", 0),
                                     ("kontrol", 0), ("kontrol", 0), ("kontrol", 0), ("dua_pilihan", 1), ("dua_pilihan", 1), ("dua_pilihan", 0)])}
    w = {"concepts": {k: 1 for k in CONCEPTS}}
    rank(b, w, "2026-12-21")
    assert w["concepts"]["budget"] == 2 and w["concepts"]["dua_pilihan"] == 2 and w["concepts"]["faq_wa"] == 0 and w["concepts"]["kontrol"] == 1
    print("self-check ok")


if __name__ == "__main__":
    test() if sys.argv[1:] == ["--test"] else main(sys.argv[1] if len(sys.argv) > 1 else "tick")
