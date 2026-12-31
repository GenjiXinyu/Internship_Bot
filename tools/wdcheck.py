"""Temporary: try Workday's job search a few ways to see what avoids HTTP 429."""
import time, requests
BOARDS = [("blueorigin","wd5","BlueOrigin"),("sierraspace","wd1","Sierra_Space_External_Career_Site"),
          ("axiomspace","wd5","External_Career_Site"),("avav","wd1","avav")]
BOT = {"User-Agent": "Mozilla/5.0 (compatible; personal-internship-alert/1.0)",
       "Accept": "application/json, text/html;q=0.9, */*;q=0.8"}
BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
           "Accept": "application/json", "Accept-Language": "en-US", "Content-Type": "application/json"}
body = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "intern"}
for t, wd, site in BOARDS:
    base = f"https://{t}.{wd}.myworkdayjobs.com"; api = f"{base}/wday/cxs/{t}/{site}/jobs"
    out = []
    r = requests.post(api, json=body, headers=BOT, timeout=30)
    out.append(f"bot-UA {r.status_code} retry-after={r.headers.get('Retry-After')} server={r.headers.get('Server')} body={r.text[:80]!r}")
    time.sleep(2)
    r = requests.post(api, json=body, headers={**BROWSER, "Origin": base, "Referer": f"{base}/en-US/{site}"}, timeout=30)
    out.append(f"browser-UA {r.status_code}")
    time.sleep(2)
    s = requests.Session(); s.headers.update(BROWSER)
    g = s.get(f"{base}/en-US/{site}", timeout=30)
    tok = s.cookies.get("CALYPSO_CSRF_TOKEN")
    h = {"Origin": base, "Referer": f"{base}/en-US/{site}"}
    if tok: h["X-CALYPSO-CSRF-TOKEN"] = tok
    r = s.post(api, json=body, headers=h, timeout=30)
    out.append(f"warm-session page={g.status_code} cookies={sorted(s.cookies.keys())} post={r.status_code} total={r.json().get('total') if r.ok else '-'}")
    print(t, *out, sep="\n   "); time.sleep(3)
