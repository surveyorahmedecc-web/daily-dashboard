"""Send due reminders as Web Push notifications.

Runs every 5 minutes from GitHub Actions (.github/workflows/remind.yml).
Reads mahami-data.json from the private data repository, and keeps which
reminders were already sent in push-state.json there (written only when
something was sent or an expired device was found).

This repository is public and so are its Action logs: print counts only,
never a task title or a subscription.
"""
import base64
import datetime as dt
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

API = "https://api.github.com"
OWNER = os.environ.get("DATA_OWNER", "")
REPO = os.environ.get("DATA_REPO", "mahami-data")
TOKEN = os.environ.get("DATA_TOKEN", "")
VAPID = os.environ.get("VAPID_PRIVATE", "")
# VAPID contact: the site's own origin (host only, no path), so no e-mail is shared.
SUBJECT = os.environ.get("VAPID_SUBJECT", f"https://{OWNER.lower()}.github.io")
LOCAL = os.environ.get("LOCAL_DATA")      # testing: read data from a file, send nothing
NOW_ISO = os.environ.get("NOW_ISO")       # testing: pretend it is this time
LOOKBACK = dt.timedelta(minutes=45)       # GitHub's scheduler can run late; catch up to 45 min
OWN_TOKEN_EXP = None                      # expiry of DATA_TOKEN, from GitHub's response header
WARN_DAYS = (14, 7, 3, 1, 0)              # warn this many days before a token runs out


def token_warnings(data, now):
    """(tag, title, body) once on each warning day, for the sync token and the reminders token."""
    out = []
    tokens = [("sync", "توكن المزامنة (mahami-sync)", (data.get("prefs") or {}).get("tokenExp")),
              ("rem", "توكن التذكيرات (mahami-reminders)", OWN_TOKEN_EXP)]
    for key, name, exp in tokens:
        if not exp:
            continue
        try:
            end = dt.datetime.strptime(exp.replace(" UTC", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        days = (end.astimezone(now.tzinfo).date() - now.date()).days
        if days in WARN_DAYS and now.hour >= 10:       # in the morning, not at midnight
            when = "النهارده" if days == 0 else "بكرة" if days == 1 else f"بعد {days} يوم"
            out.append((f"k:{key}:{now.date()}", f"🔑 {name} هيخلص {when}",
                        "اعمل توكن جديد بنفس الإعدادات من github.com/settings/personal-access-tokens وحطه مكان القديم"))
    return out


def gh(path, method="GET", body=None):
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "mahami-reminders"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            global OWN_TOKEN_EXP
            OWN_TOKEN_EXP = r.headers.get("github-authentication-token-expiration") or OWN_TOKEN_EXP
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def read_file(name):
    status, j = gh(f"/repos/{OWNER}/{REPO}/contents/{name}")
    if status == 404:
        return None, None
    if status != 200:
        sys.exit(f"cannot read {name}: HTTP {status}")
    return json.loads(base64.b64decode(j["content"]).decode("utf-8")), j["sha"]


def live(m):
    return [x for x in (m or {}).values() if not x.get("del")]


def js_weekday(d):            # JavaScript getDay(): Sunday = 0
    return (d.weekday() + 1) % 7


def scheduled(r, ds, d):
    if r.get("del") or ds < r.get("from", "") or (r.get("until") and ds >= r["until"]):
        return False
    days = r.get("days") or []
    if days and len(days) < 7 and js_weekday(d) not in days:
        return False
    return not ((r.get("skip") or {}).get(ds) or [0])[0]


def rec_done(r, ds):
    return bool(((r.get("doneOn") or {}).get(ds) or [0])[0])


def due_events(data, start, end, tz):
    """(tag, title, body) for every reminder whose time falls in (start, end]."""
    events = []
    for d in sorted({start.date(), end.date()}):
        ds = d.isoformat()

        def at(hhmm):
            h, m = (int(x) for x in hhmm.split(":"))
            return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=tz)

        todo = []
        for t in live(data.get("tasks")):
            if t.get("day") == ds and not t.get("done"):
                todo.append(t["title"])
                if t.get("at") and start < at(t["at"]) <= end:
                    events.append((f"t:{t['id']}:{ds}", "⏰ " + t["title"], f"تذكير الساعة {t['at']}"))
        for r in live(data.get("recurring")):
            if scheduled(r, ds, d) and not rec_done(r, ds):
                todo.append(r["title"])
                if r.get("at") and start < at(r["at"]) <= end:
                    events.append((f"r:{r['id']}:{ds}", "🔁 " + r["title"], f"تذكير الساعة {r['at']}"))
        digest = (data.get("prefs") or {}).get("digest")
        if digest and start < at(digest) <= end:
            inbox = [t for t in live(data.get("tasks")) if not t.get("day") and not t.get("done")]
            if todo or inbox:
                body = "، ".join(todo[:3]) + ("…" if len(todo) > 3 else "")
                if inbox:
                    body += (" — " if body else "") + f"و{len(inbox)} في قائمتك"
                events.append((f"d:{ds}", f"☀️ عندك {len(todo)} مهام النهارده", body))
    return events


def main():
    if LOCAL:
        with open(LOCAL, encoding="utf-8") as f:
            data = json.load(f)
        state, sha = None, None
    else:
        if not (TOKEN and VAPID and OWNER):
            print("reminders not set up yet: add the DATA_TOKEN and VAPID_PRIVATE secrets")
            return
        data, _ = read_file("mahami-data.json")
        if not data:
            print("no data file yet")
            return
        state, sha = read_file("push-state.json")

    try:
        tz = ZoneInfo((data.get("prefs") or {}).get("tz") or "Africa/Cairo")
    except Exception:
        tz = ZoneInfo("Africa/Cairo")
    now = dt.datetime.fromisoformat(NOW_ISO).astimezone(tz) if NOW_ISO else dt.datetime.now(tz)

    state = state or {}
    sent_log = {k: v for k, v in (state.get("sent") or {}).items() if v > now.timestamp() - 2 * 86400}
    dead = set(state.get("dead") or [])
    changed = len(sent_log) != len(state.get("sent") or {})

    events = [e for e in due_events(data, now - LOOKBACK, now, tz) + token_warnings(data, now) if e[0] not in sent_log]
    subs = [s for s in live(data.get("subs")) if s.get("sub", {}).get("endpoint")]
    sent = failed = 0

    if LOCAL:
        for tag, title, body in events:
            print("WOULD SEND", tag, "|", title, "|", body)
        print(f"events={len(events)} devices={len(subs)}")
        return

    from pywebpush import webpush, WebPushException
    for tag, title, body in events:
        delivered = False
        for s in subs:
            key = hashlib.sha256(s["sub"]["endpoint"].encode()).hexdigest()[:16]
            if key in dead:
                continue
            try:
                webpush(subscription_info=s["sub"], ttl=3600, vapid_private_key=VAPID,
                        vapid_claims={"sub": SUBJECT},
                        data=json.dumps({"title": title, "body": body, "tag": tag}, ensure_ascii=False))
                sent += 1
                delivered = True
            except WebPushException as e:
                code = e.response.status_code if e.response is not None else 0
                if code in (404, 410):
                    dead.add(key)
                    changed = True
                else:
                    failed += 1
        if delivered or not subs:
            sent_log[tag] = now.timestamp()
            changed = True

    print(f"events={len(events)} devices={len(subs)} sent={sent} failed={failed} expired={len(dead)}")
    if changed:
        body = {"message": "reminders state",
                "content": base64.b64encode(json.dumps({"sent": sent_log, "dead": sorted(dead)}).encode()).decode()}
        if sha:
            body["sha"] = sha
        status, _ = gh(f"/repos/{OWNER}/{REPO}/contents/push-state.json", "PUT", body)
        if status not in (200, 201):
            print(f"state not saved: HTTP {status}")


if __name__ == "__main__":
    main()
