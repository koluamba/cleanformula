"""
Сбор данных для мини-приложения Clean Formula: просмотры роликов + продажи WB + подменные артикулы.

Источники:
  • Instagram, TikTok, VK — Apify (секрет APIFY_TOKEN), раз в socialEveryDays дней
  • YouTube — YouTube Data API (секрет YOUTUBE_API_KEY), каждый день
  • WB — токен кабинета (секрет WB_TOKEN), каждый день:
      - статистика: заказы, выкупы, возвраты, остатки (statistics-api)
      - воронка по дням: переходы, корзины, заказы (seller-analytics-api, sales-funnel/products/history)
      - подменные артикулы WW…: переходы, корзины, заказы по дням (search-report, includeSubstitutedSKUs)

Аккаунты и даты (start — с какой даты ролик считается нашим, end — с какой даты уже НЕ наш)
лежат в config.json. Результат — data.json рядом с index.html (поле "raw" — история замеров).
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "data.json")
with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
    CFG = json.load(f)

MSK = dt.timezone(dt.timedelta(hours=3))
TODAY = dt.datetime.now(MSK).date()
SNAP = TODAY - dt.timedelta(days=1)                   # замер = итог вчерашнего дня (МСК)
START = dt.date.fromisoformat(CFG["startDate"])
WINDOW_DAYS = int(CFG.get("dailyWindowDays", 14))
FULL_EVERY = int(CFG.get("fullRefreshDays", 7))
SOCIAL_EVERY = int(CFG.get("socialEveryDays", 2))
LIMIT = 300
FULL = True
WB_PAUSE = 21                                           # аналитика WB: 3 запроса в минуту
STAT_PAUSE = 62                                         # статистика WB: 1 запрос в минуту на метод

ACCOUNTS = []
for team in CFG["teams"]:
    for a in team["accounts"]:
        ACCOUNTS.append(dict(a, team=team["name"],
                             start=max(START, dt.date.fromisoformat(a.get("start") or str(START))),
                             end=dt.date.fromisoformat(a["end"]) if a.get("end") else None))

ERRORS, DEBUG = [], []
SECRETS = []
for _k in ("APIFY_TOKEN", "YOUTUBE_API_KEY", "WB_TOKEN", "OZON_API_KEY", "OZON_CLIENT_ID"):
    if os.environ.get(_k):
        os.environ[_k] = os.environ[_k].strip()
        SECRETS.append(os.environ[_k])


def log(*a):
    print(*a, flush=True)


def fail(where, e):
    msg = f"{where}: {e}"
    for s in SECRETS:
        msg = msg.replace(s, "***")
    msg = msg[:300]
    ERRORS.append(msg)
    log("⚠️ ", msg)


def http(method, url, body=None, timeout=120, retries=2, headers=None, retry_codes=(500, 502, 503, 504)):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"} if body is not None else {}
    h.update(headers or {})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method=method),
                                        timeout=timeout) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else None
        except urllib.error.HTTPError as e:
            if e.code not in retry_codes or attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))
        except urllib.error.URLError:
            if attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))


def d(s):
    if s in (None, ""):
        return None
    try:
        if isinstance(s, (int, float)):
            return dt.datetime.fromtimestamp(s, MSK).date()
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(MSK).date()
    except Exception:
        try:
            return dt.date.fromisoformat(str(s)[:10])
        except Exception:
            return None


def title_of(s, n=80):
    lines = [l.strip() for l in (s or "").splitlines() if l.strip() and not l.strip().startswith("#")]
    s = lines[0] if lines else ""
    return (s[: n - 1] + "…") if len(s) > n else (s or "Ролик без описания")


CODE_RE = re.compile(r"WW\s*(\d{4,})", re.I)


def parse_codes(*texts):
    out = []
    for t in texts:
        for m in CODE_RE.finditer(t or ""):
            c = "WW" + m.group(1)
            if c not in out:
                out.append(c)
    return out


def since_of(acc):
    if FULL:
        return acc["start"]
    return max(acc["start"], TODAY - dt.timedelta(days=WINDOW_DAYS))


def ours(acc, pub):
    """Ролик наш, если опубликован в окне [start, end) аккаунта."""
    if pub is None:
        return True
    return pub >= acc["start"] and (acc["end"] is None or pub < acc["end"])


def video(acc, vid, url, text, pub, views):
    return dict(id=vid, platform=acc["platform"], team=acc["team"], account=acc["handle"],
                url=url, title=title_of(text), published=str(pub or SNAP), views=int(views or 0),
                codes=parse_codes(text))


# ───────────────────────── соцсети ─────────────────────────
def apify(actor, inp):
    tok = os.environ.get("APIFY_TOKEN")
    if not tok:
        raise RuntimeError("APIFY_TOKEN не задан в Secrets")
    base = "https://api.apify.com/v2"
    try:
        run = http("POST", f"{base}/acts/{actor}/runs?token={tok}", inp)["data"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Apify {actor}: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}")
    rid = run["id"]
    for _ in range(40):
        run = http("GET", f"{base}/actor-runs/{rid}?token={tok}&waitForFinish=60", timeout=90)["data"]
        if run["status"] in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
            break
    if run["status"] not in ("SUCCEEDED", "TIMED-OUT"):
        raise RuntimeError(f"Apify {actor}: запуск завершился со статусом {run['status']}")
    items = http("GET", f"{base}/datasets/{run['defaultDatasetId']}/items?token={tok}&clean=true&format=json")
    log(f"Apify {actor}: {len(items or [])} записей")
    return items or []


def collect_instagram(acc):
    items = apify("apify~instagram-scraper", {
        "directUrls": [f"https://www.instagram.com/{acc['handle']}/"],
        "resultsType": "posts", "resultsLimit": LIMIT,
        "onlyPostsNewerThan": str(since_of(acc)), "addParentData": False})
    out = []
    for x in items:
        views = x.get("videoPlayCount") or x.get("videoViewCount")
        if x.get("error") or views is None:
            continue
        pub = d(x.get("timestamp"))
        if not ours(acc, pub):
            continue
        out.append(video(acc, "ig_" + str(x.get("shortCode") or x.get("id")), x.get("url"),
                         x.get("caption"), pub, views))
    return out


def collect_tiktok(acc):
    items = apify("clockworks~tiktok-scraper", {
        "profiles": [acc["handle"]], "resultsPerPage": LIMIT, "oldestPostDate": str(since_of(acc)),
        "profileSorting": "latest", "shouldDownloadVideos": False, "shouldDownloadCovers": False,
        "shouldDownloadSubtitles": False, "shouldDownloadSlideshowImages": False})
    bad = [x.get("errorCode") or x.get("error") for x in items if x.get("errorCode") or x.get("playCount") is None]
    out = []
    for x in items:
        if x.get("errorCode") or x.get("playCount") is None:
            continue
        pub = d(x.get("createTimeISO") or x.get("createTime"))
        if not ours(acc, pub):
            continue
        out.append(video(acc, "tt_" + str(x.get("id")), x.get("webVideoUrl"), x.get("text"), pub, x["playCount"]))
    if not out and bad:
        raise RuntimeError(f"TikTok не отдал профиль: {bad[0]}")
    return out


def collect_vk(acc):
    h = acc["handle"]
    m = re.fullmatch(r"(id|club|public)(\d+)", h)
    author = (f"https://vk.com/clips{m.group(2)}" if m.group(1) == "id" else f"https://vk.com/clips-{m.group(2)}") \
        if m else f"https://vk.com/{h}"
    items = apify("automation-lab~vk-clips-scraper",
                  {"mode": "author", "authors": [author], "maxItems": 200 if FULL else 60})
    out = []
    for x in items:
        url = x.get("clipUrl") or x.get("url") or ""
        mm = re.search(r"(?:clip|video)(-?\d+)_(\d+)", url)
        if not mm or x.get("views") is None:
            continue
        pub = d(x.get("publishedAt"))
        if not ours(acc, pub):
            continue
        out.append(video(acc, f"vk_{mm.group(1)}_{mm.group(2)}", url, x.get("caption") or x.get("title"),
                         pub, x.get("views")))
    return out


def collect_youtube(acc):
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        raise RuntimeError("YOUTUBE_API_KEY не задан в Secrets")
    api = "https://www.googleapis.com/youtube/v3"
    h = acc["handle"].strip()
    q = f"id={h}" if h.startswith("UC") else f"forHandle={urllib.parse.quote(h)}"
    ch = http("GET", f"{api}/channels?part=contentDetails&{q}&key={key}")
    if not (ch or {}).get("items"):
        raise RuntimeError(f"канал {h} не найден")
    uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token, since = [], "", since_of(acc)
    for _ in range(8):
        pl = http("GET", f"{api}/playlistItems?part=contentDetails&maxResults=50&playlistId={uploads}&key={key}"
                         + (f"&pageToken={token}" if token else ""))
        stop = False
        for it in pl.get("items", []):
            pub = d(it["contentDetails"].get("videoPublishedAt"))
            if pub and pub < since:
                stop = True
                continue
            ids.append(it["contentDetails"]["videoId"])
        token = pl.get("nextPageToken")
        if stop or not token:
            break
    out = []
    for i in range(0, len(ids), 50):
        v = http("GET", f"{api}/videos?part=statistics,snippet&id={','.join(ids[i:i + 50])}&key={key}")
        for x in v.get("items", []):
            pub = d(x["snippet"].get("publishedAt"))
            if not ours(acc, pub):
                continue
            sn = x["snippet"]
            out.append(video(acc, "yt_" + x["id"], f"https://youtu.be/{x['id']}",
                             (sn.get("title") or "") + "\n" + (sn.get("description") or ""),
                             pub, x.get("statistics", {}).get("viewCount", 0)))
            out[-1]["title"] = title_of(sn.get("title"))
    return out


COLLECT = {"instagram": collect_instagram, "tiktok": collect_tiktok, "youtube": collect_youtube, "vk": collect_vk}


# ───────────────────────── WB ─────────────────────────
WB_LOG = []


def wb(method, url, body=None):
    """Запрос к WB с уважением к лимитам: при 429 ждём, сколько сказал WB (до 2 минут)."""
    tok = os.environ["WB_TOKEN"]
    for attempt in range(3):
        try:
            return http(method, url, body, headers={"Authorization": tok}, retries=1)
        except urllib.error.HTTPError as e:
            txt = e.read()[:300].decode("utf-8", "replace")
            if e.code == 429 and attempt < 2:
                wait = int(e.headers.get("X-Ratelimit-Retry") or e.headers.get("Retry-After") or 30)
                WB_LOG.append({"url": url.split("?")[0][-60:], "code": 429, "wait": wait})
                if wait > 130:
                    raise RuntimeError(f"WB лимит: ждать {wait} сек — продолжу в следующий запуск")
                time.sleep(wait + 2)
                continue
            raise RuntimeError(f"HTTP {e.code} {txt}")


def stat_pages(path, date_from):
    """statistics-api: заказы/продажи с даты (по дате изменения), постранично."""
    rows, frm = [], date_from
    for page in range(6):
        if page:
            time.sleep(STAT_PAUSE)
        j = wb("GET", f"https://statistics-api.wildberries.ru{path}?dateFrom={urllib.parse.quote(frm)}&flag=0") or []
        rows += j
        if len(j) < 80000:
            break
        frm = j[-1]["lastChangeDate"]
    return rows


def collect_wb_stats(raw):
    meta = raw.setdefault("wbMeta", {})

    def note(r):
        nm = str(r.get("nmId"))
        m = meta.setdefault(nm, {})
        for k_src, k in (("supplierArticle", "vendor"), ("subject", "subject"), ("brand", "brand"), ("category", "category")):
            if r.get(k_src):
                m[k] = r[k_src]
        return nm

    orders = stat_pages("/api/v1/supplier/orders", str(START))
    od = {}
    for r in orders:
        day = str(r.get("date", ""))[:10]
        if day < str(START):
            continue
        nm = note(r)
        a = od.setdefault(day, {}).setdefault(nm, [0, 0, 0, 0])
        a[0] += 1
        a[1] += round(r.get("priceWithDisc") or 0)
        if r.get("isCancel"):
            a[2] += 1
            a[3] += round(r.get("priceWithDisc") or 0)
    raw["wbOrders"] = od
    log(f"WB заказы: {len(orders)} строк")

    time.sleep(STAT_PAUSE)
    sales = stat_pages("/api/v1/supplier/sales", str(START))
    sd = {}
    for r in sales:
        day = str(r.get("date", ""))[:10]
        if day < str(START):
            continue
        nm = note(r)
        a = sd.setdefault(day, {}).setdefault(nm, [0, 0, 0, 0, 0])
        price, pay = round(r.get("priceWithDisc") or 0), round(r.get("forPay") or 0)
        if str(r.get("saleID", "")).startswith("R") or price < 0:
            a[3] += 1
            a[4] += abs(price)
        else:
            a[0] += 1
            a[1] += price
            a[2] += pay
    raw["wbSales"] = sd
    log(f"WB продажи: {len(sales)} строк")

    try:
        collect_wb_stocks(raw)
    except Exception as e:
        DEBUG.append({"wbStocks": str(e)[:300]})


def collect_wb_stocks(raw):
    """Остатки на складах WB (отчёт об остатках, аналитика) — на текущий день."""
    meta = raw.setdefault("wbMeta", {})
    stock, off = {}, 0
    for _ in range(10):
        time.sleep(WB_PAUSE)
        j = wb("POST", "https://seller-analytics-api.wildberries.ru/api/v2/stocks-report/products/products",
               {"currentPeriod": {"start": str(TODAY), "end": str(TODAY)}, "stockType": "",
                "skipDeletedNm": True, "orderBy": {"field": "stockCount", "mode": "desc"},
                "limit": 1000, "offset": off})
        d_ = (j or {}).get("data", j) or {}
        items = d_.get("items") or []
        for it in items:
            nm = str(it.get("nmID") or it.get("nmId"))
            m = meta.setdefault(nm, {})
            for k_src, k in (("vendorCode", "vendor"), ("brandName", "brand"), ("name", "title")):
                if it.get(k_src) and not m.get(k):
                    m[k] = it[k_src]
            stock[nm] = [int((it.get("metrics") or {}).get("stockCount") or 0), 0, 0]
        if len(items) < 1000:
            break
        off += 1000
    raw["wbStocks"] = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "nm": stock}
    log(f"WB остатки: {len(stock)} карточек")


def funnel_products(start, end):
    res, off = [], 0
    while True:
        j = wb("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products",
               {"selectedPeriod": {"start": start, "end": end}, "limit": 1000, "offset": off})
        p = ((j or {}).get("data") or {}).get("products") or []
        res += p
        if len(p) < 1000:
            return res
        off += 1000
        time.sleep(WB_PAUSE)


def days_between(a, b):
    out, x = [], a
    while x <= b:
        out.append(x)
        x += dt.timedelta(days=1)
    return out


def collect_wb_funnel(raw):
    """Переходы/корзины/заказы по карточкам по дням."""
    meta = raw.setdefault("wbMeta", {})
    fd = raw.setdefault("funnelDays", {})
    if SNAP < START:
        return
    prods = funnel_products(str(START), str(SNAP))
    nms = []
    for it in prods:
        p = it.get("product") or {}
        nm = str(p.get("nmId"))
        st = ((it.get("statistic") or {}).get("selected") or {})
        m = meta.setdefault(nm, {})
        m.update({"title": p.get("title") or m.get("title", ""), "vendor": p.get("vendorCode") or m.get("vendor", ""),
                  "brand": p.get("brandName") or m.get("brand", "")})
        if st.get("avgPrice"):
            m["avgPrice"] = st["avgPrice"]
        if st.get("openCount") or st.get("orderCount") or st.get("cartCount"):
            nms.append(int(nm))
    raw["funnelTotal"] = {str((it.get("product") or {}).get("nmId")): [
        ((it.get("statistic") or {}).get("selected") or {}).get(k, 0)
        for k in ("openCount", "cartCount", "orderCount", "orderSum", "buyoutCount", "buyoutSum")] for it in prods}
    log(f"WB воронка: {len(prods)} карточек, с активностью {len(nms)}")
    if not nms:
        return
    # какие дни качать: отсутствующие + последние 7 (WB досчитывает задним числом)
    need = [x for x in days_between(START, SNAP) if str(x) not in fd or x > SNAP - dt.timedelta(days=7)]
    weeks = []
    for x in need:
        if not weeks or (x - weeks[-1][0]).days >= 7 or (x - weeks[-1][1]).days > 1:
            weeks.append([x, x])
        else:
            weeks[-1][1] = x
    used_history = True
    for a, b in weeks:
        got = {str(x): {} for x in days_between(a, b)}
        try:
            for i in range(0, len(nms), 20):
                time.sleep(WB_PAUSE)
                j = wb("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products/history",
                       {"selectedPeriod": {"start": str(a), "end": str(b)}, "nmIds": nms[i:i + 20],
                        "skipDeletedNm": False, "aggregationLevel": "day"})
                items = j.get("data") if isinstance(j, dict) else j
                if isinstance(items, dict):
                    items = items.get("products") or items.get("items") or []
                for it in items or []:
                    nm = str((it.get("product") or {}).get("nmId") or it.get("nmId"))
                    for h in it.get("history") or []:
                        day = str(h.get("date", ""))[:10]
                        if day in got:
                            got[day][nm] = [h.get("openCount", 0), h.get("cartCount", 0), h.get("orderCount", 0),
                                            h.get("orderSum", 0), h.get("buyoutCount", 0), h.get("buyoutSum", 0)]
        except RuntimeError as e:
            used_history = False
            DEBUG.append({"funnelHistory": str(e)[:200]})
            break
        fd.update(got)
    if not used_history:
        # запасной путь: по одному дню через общий метод (только недостающие дни, не больше 40 за запуск)
        miss = [x for x in need if str(x) not in fd or x > SNAP - dt.timedelta(days=3)][:40]
        for x in miss:
            time.sleep(WB_PAUSE)
            row = {}
            for it in funnel_products(str(x), str(x)):
                p, st = it.get("product") or {}, ((it.get("statistic") or {}).get("selected") or {})
                if st.get("openCount") or st.get("orderCount") or st.get("cartCount"):
                    row[str(p.get("nmId"))] = [st.get(k, 0) for k in
                                               ("openCount", "cartCount", "orderCount", "orderSum", "buyoutCount", "buyoutSum")]
            fd[str(x)] = row
    raw["funnelMode"] = "history" if used_history else "days"
    log(f"WB воронка по дням: {len(fd)} дней ({raw['funnelMode']})")


def collect_wb_subs(raw):
    """Подменные артикулы WW…: по дням. Нужна подписка «Джем» в кабинете."""
    meta = raw.get("wbMeta", {})
    sd = raw.setdefault("subsDays", {})
    nms = sorted(int(n) for n, m in meta.items() if n.isdigit())
    if not nms or SNAP < START:
        return
    need = [x for x in days_between(START, SNAP) if str(x) not in sd or x > SNAP - dt.timedelta(days=3)]
    need = need[-45:]   # не больше 45 дней за запуск, остальное — в следующий
    url = "https://seller-analytics-api.wildberries.ru/api/v2/search-report/product/search-texts"
    for x in sorted(need, reverse=True):
        row = {}
        try:
            for i in range(0, len(nms), 50):
                time.sleep(WB_PAUSE)
                j = wb("POST", url, {"currentPeriod": {"start": str(x), "end": str(x)}, "nmIds": nms[i:i + 50],
                                     "topOrderBy": "openCard", "orderBy": {"field": "openCard", "mode": "desc"},
                                     "limit": 30, "includeSubstitutedSKUs": True, "includeSearchTexts": False})
                for it in ((j or {}).get("data") or {}).get("items") or []:
                    m = CODE_RE.search(it.get("text") or "")
                    if not m:
                        continue
                    code, nm = "WW" + m.group(1), str(it.get("nmId"))
                    cur = lambda v: (v or {}).get("current", 0) if isinstance(v, dict) else (v or 0)
                    a = row.setdefault(code, {}).setdefault(nm, [0, 0, 0])
                    a[0] += cur(it.get("openCard"))
                    a[1] += cur(it.get("addToCart"))
                    a[2] += cur(it.get("orders"))
        except RuntimeError as e:
            s = str(e)
            if "Jam" in s or "Джем" in s or "subscription" in s.lower():
                raw["subsAccess"] = "jam"
                fail("WB подменные", "нужна подписка «Джем» в кабинете WB — без неё WB не отдаёт статистику по подменным артикулам")
            else:
                fail("WB подменные", s)
            break
        sd[str(x)] = row
        raw["subsAccess"] = "ok"
    log(f"WB подменные: {len(sd)} дней")


# ───────────────────────── Ozon ─────────────────────────
OZ_METRICS = ["ordered_units", "revenue", "hits_view", "hits_tocart", "session_view",
              "delivered_units", "returns", "cancellations"]


def ozon(path, body):
    cid = os.environ.get("OZON_CLIENT_ID") or str(CFG.get("ozonClientId") or "")
    key = os.environ.get("OZON_API_KEY")
    for attempt in range(3):
        try:
            return http("POST", "https://api-seller.ozon.ru" + path, body, retries=1,
                        headers={"Client-Id": cid, "Api-Key": key})
        except urllib.error.HTTPError as e:
            txt = e.read()[:300].decode("utf-8", "replace")
            if e.code == 429 and attempt < 2:
                time.sleep(65)
                continue
            raise RuntimeError(f"HTTP {e.code} {txt}")


def collect_ozon(raw):
    """Ozon: заказы, выручка, просмотры, корзины по дням и товарам (аналитика продавца) + остатки."""
    if SNAP < START:
        return
    metrics = list(OZ_METRICS)
    rows, off = [], 0
    for page in range(20):
        body = {"date_from": str(START), "date_to": str(SNAP), "metrics": metrics,
                "dimension": ["day", "sku"], "limit": 1000, "offset": off}
        try:
            j = ozon("/v1/analytics/data", body)
        except RuntimeError as e:
            if page == 0 and metrics != ["ordered_units", "revenue"] and ("403" in str(e) or "400" in str(e)):
                DEBUG.append({"ozonMetrics": str(e)[:200]})
                metrics = ["ordered_units", "revenue"]      # без Premium доступны только базовые метрики
                time.sleep(65)
                continue
            raise
        data = ((j or {}).get("result") or {}).get("data") or []
        rows += data
        if len(data) < 1000:
            break
        off += 1000
        time.sleep(65)
    days, items = {}, raw.setdefault("ozItems", {})
    for r in rows:
        dims = r.get("dimensions") or []
        if len(dims) < 2:
            continue
        day, sku = str(dims[0].get("id"))[:10], str(dims[1].get("id"))
        items.setdefault(sku, {})["name"] = dims[1].get("name") or items.get(sku, {}).get("name", sku)
        vals = dict(zip(metrics, r.get("metrics") or []))
        days.setdefault(day, {})[sku] = [round(vals.get(k) or 0) for k in OZ_METRICS]
    raw["ozDays"] = days
    raw["ozMetrics"] = metrics
    log(f"Ozon: {len(rows)} строк, товаров {len(items)}, метрики: {', '.join(metrics)}")
    try:
        time.sleep(5)
        j = ozon("/v2/analytics/stock_on_warehouses", {"limit": 1000, "offset": 0, "warehouse_type": "ALL"})
        st = {}
        for r in ((j or {}).get("result") or {}).get("rows") or []:
            sku = str(r.get("sku"))
            st[sku] = st.get(sku, 0) + (r.get("free_to_sell_amount") or 0)
            if r.get("item_name"):
                items.setdefault(sku, {})["name"] = items.get(sku, {}).get("name") or r["item_name"]
            if r.get("item_code"):
                items.setdefault(sku, {})["code"] = r["item_code"]
        raw["ozStocks"] = st
    except Exception as e:
        DEBUG.append({"ozonStocks": str(e)[:200]})


# ───────────────────────── сборка data.json ─────────────────────────
def round_keep_total(xs):
    out, acc, prev = [], 0.0, 0
    for x in xs:
        acc += x
        r = round(acc)
        out.append(r - prev)
        prev = r
    return out


def build(raw):
    dates = [str(x) for x in days_between(START, max(SNAP, START))]
    idx = {s: i for i, s in enumerate(dates)}
    N = len(dates)
    videos = []
    for vid, v in raw.get("videos", {}).items():
        daily, prev, prev_s = [0.0] * N, None, None
        for s in sorted(v["snap"]):
            views = v["snap"][s]
            if prev is None:
                at = max(v["published"], dates[0])
                daily[idx.get(at, idx.get(s, N - 1))] += views
            else:
                inc = max(0, views - prev)
                gap = [x for x in dates if prev_s < x <= s]
                for x in gap or [s]:
                    if x in idx:
                        daily[idx[x]] += inc / max(1, len(gap))
            prev, prev_s = views, s
        videos.append(dict(id=vid, platform=v["platform"], team=v["team"], account=v["account"],
                           title=v["title"], url=v["url"], published=v["published"], codes=v.get("codes", []),
                           daily=round_keep_total(daily)))
    teams = [dict(name=t["name"], note=t.get("note", ""),
                  accounts=[dict(platform=a["platform"], handle=a["handle"],
                                 start=max(str(START), a.get("start") or str(START)), end=a.get("end") or "",
                                 note=a.get("note", "")) for a in t["accounts"]]) for t in CFG["teams"]]

    # WB: карточки
    meta, fd = raw.get("wbMeta", {}), raw.get("funnelDays", {})
    od, sd = raw.get("wbOrders", {}), raw.get("wbSales", {})
    stock = (raw.get("wbStocks") or {}).get("nm", {})
    nms = set(meta)
    cards = []
    for nm in sorted(nms):
        f = [fd.get(s, {}).get(nm, [0] * 6) for s in dates]
        o = [od.get(s, {}).get(nm, [0] * 4) for s in dates]
        s_ = [sd.get(s, {}).get(nm, [0] * 5) for s in dates]
        if not any(any(x) for x in f + o + s_) and not stock.get(nm):
            continue
        m = meta[nm]
        cards.append(dict(nm=nm, title=m.get("title") or m.get("subject") or nm, vendor=m.get("vendor", ""),
                          brand=m.get("brand", ""), subject=m.get("subject", ""),
                          f=[x[:4] for x in f], o=o, s=s_, stock=stock.get(nm, [0, 0, 0])))
    # средняя цена заказа карточки по дням → рубли подменных
    price = {}
    for c in cards:
        so = sum(x[2] for x in c["f"]) or sum(x[0] for x in c["o"])
        ss = sum(x[3] for x in c["f"]) or sum(x[1] for x in c["o"])
        price[c["nm"]] = ss / so if so else (meta.get(c["nm"], {}).get("avgPrice") or 0)
    subs_days = raw.get("subsDays", {})
    codes = {}
    for s, row in subs_days.items():
        if s not in idx:
            continue
        for code, per_nm in row.items():
            c = codes.setdefault(code, {"code": code, "nms": {}, "daily": [[0, 0, 0, 0] for _ in dates]})
            for nm, (o, k, n) in per_nm.items():
                c["nms"][nm] = c["nms"].get(nm, 0) + o
                day = c["daily"][idx[s]]
                day[0] += o; day[1] += k; day[2] += n
                day[3] += round(n * price.get(nm, 0))
    vid_codes = {}
    for v in videos:
        for c in v["codes"]:
            vid_codes.setdefault(c, []).append(v["id"])
    subs = []
    for code, c in codes.items():
        main = max(c["nms"], key=c["nms"].get) if c["nms"] else ""
        subs.append(dict(code=code, nm=main, nms=sorted(c["nms"], key=c["nms"].get, reverse=True),
                         daily=c["daily"], videos=len(vid_codes.get(code, []))))
    for code, ids in vid_codes.items():         # коды из роликов без переходов — тоже показываем
        if code not in codes:
            subs.append(dict(code=code, nm="", nms=[], daily=[[0, 0, 0, 0] for _ in dates], videos=len(ids)))
    oz_days, oz_items, oz_st = raw.get("ozDays", {}), raw.get("ozItems", {}), raw.get("ozStocks", {})
    oz = []
    for sku, it in oz_items.items():
        daily = [oz_days.get(s, {}).get(sku, [0] * 8) for s in dates]
        if any(any(x) for x in daily) or oz_st.get(sku):
            oz.append(dict(sku=sku, name=it.get("name", sku), code=it.get("code", ""), d=daily, stock=oz_st.get(sku)))
    ozout = dict(items=oz, metrics=raw.get("ozMetrics", []), on=bool(oz_days or oz_items))
    wbout = dict(cards=cards, subs=subs, subsAccess=raw.get("subsAccess", ""),
                 subsDays=len(subs_days), stocksAt=(raw.get("wbStocks") or {}).get("at", ""),
                 funnelMode=raw.get("funnelMode", ""))
    return {"updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "brand": CFG.get("brand", ""), "startDate": str(START), "dates": dates, "teams": teams,
            "videos": videos, "wb": wbout, "ozon": ozout, "errors": ERRORS, "debug": DEBUG + WB_LOG[-20:], "raw": raw}


def main():
    global FULL
    raw = {}
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, encoding="utf-8") as f:
                raw = json.load(f).get("raw", {})
        except Exception as e:
            fail("data.json", e)
    sched = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    if sched and raw.get("lastOk") == str(TODAY):
        log("Сегодня данные уже собраны — запасной запуск пропускаю")
        return
    seed = {}
    try:
        with open(os.path.join(ROOT, "seed.json"), encoding="utf-8") as f:
            seed = json.load(f)
    except Exception:
        pass
    vids = raw.setdefault("videos", {})
    last_full, last_social = raw.get("lastFull"), raw.get("lastSocial")
    social_due = (not sched or not last_social
                  or (TODAY - dt.date.fromisoformat(last_social)).days >= SOCIAL_EVERY)
    FULL = (os.environ.get("FULL_REFRESH") == "1" or not last_full
            or (TODAY - dt.date.fromisoformat(last_full)).days >= FULL_EVERY)
    log("Режим:", "полный прогон" if FULL else f"ролики за {WINDOW_DAYS} дн.",
        "| соцсети:", "да" if social_due else "нет (раз в %d дн.)" % SOCIAL_EVERY)

    ok_all, social_ok, social_got = True, True, 0
    for acc in ACCOUNTS:
        name = f"{acc['platform']} {acc['handle']}"
        if acc["platform"] != "youtube" and not social_due:
            continue
        if acc["end"] and since_of(acc) >= acc["end"]:
            DEBUG.append({"account": name, "skip": "аккаунт уже не наш, старые ролики обновятся при полном прогоне"})
            continue
        try:
            got = COLLECT[acc["platform"]](acc)
        except Exception as e:
            fail(name, e)
            DEBUG.append({"account": name, "fail": str(e)[:200]})
            ok_all = social_ok = False
            continue
        DEBUG.append({"account": name, "videos": len(got), "since": str(since_of(acc))})
        log(f"{name}: {len(got)} роликов с {since_of(acc)}")
        if acc["platform"] != "youtube":
            social_got += len(got)
        for v in got:
            new = v["id"] not in vids
            rec = vids.setdefault(v["id"], {"snap": {}})
            if new and v["id"] in seed:
                rec["snap"].update({s: n for s, n in seed[v["id"]].items() if s < str(SNAP)})
            rec.update({k: v[k] for k in ("platform", "team", "account", "url", "title", "published", "codes")})
            rec["snap"][str(SNAP)] = max(v["views"], rec["snap"].get(str(SNAP), 0))

    if os.environ.get("WB_TOKEN"):
        for name, fn in (("WB статистика", collect_wb_stats), ("WB воронка", collect_wb_funnel),
                         ("WB подменные", collect_wb_subs)):
            try:
                fn(raw)
            except Exception as e:
                fail(name, e)
                ok_all = False
    else:
        fail("WB", "WB_TOKEN не задан в Secrets")
    if os.environ.get("OZON_API_KEY"):
        try:
            collect_ozon(raw)
        except Exception as e:
            fail("Ozon", e)
            ok_all = False

    if social_due and social_got:
        raw["lastSocial"] = str(TODAY)
    if FULL and social_ok and social_due:
        raw["lastFull"] = str(TODAY)
    if ok_all:
        raw["lastOk"] = str(TODAY)
    out = build(raw)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Готово: {len(out['videos'])} роликов, карточек WB {len(out['wb']['cards'])}, "
        f"подменных {len(out['wb']['subs'])}, ошибок: {len(ERRORS)}")


if __name__ == "__main__":
    main()
    sys.exit(0)
"""
Сбор данных для мини-приложения Clean Formula: просмотры роликов + продажи WB + подменные артикулы.

Источники:
  • Instagram, TikTok, VK — Apify (секрет APIFY_TOKEN), раз в socialEveryDays дней
  • YouTube — YouTube Data API (секрет YOUTUBE_API_KEY), каждый день
  • WB — токен кабинета (секрет WB_TOKEN), каждый день:
      - статистика: заказы, выкупы, возвраты, остатки (statistics-api)
      - воронка по дням: переходы, корзины, заказы (seller-analytics-api, sales-funnel/products/history)
      - подменные артикулы WW…: переходы, корзины, заказы по дням (search-report, includeSubstitutedSKUs)

Аккаунты и даты (start — с какой даты ролик считается нашим, end — с какой даты уже НЕ наш)
лежат в config.json. Результат — data.json рядом с index.html (поле "raw" — история замеров).
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "data.json")
with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
    CFG = json.load(f)

MSK = dt.timezone(dt.timedelta(hours=3))
TODAY = dt.datetime.now(MSK).date()
SNAP = TODAY - dt.timedelta(days=1)                   # замер = итог вчерашнего дня (МСК)
START = dt.date.fromisoformat(CFG["startDate"])
WINDOW_DAYS = int(CFG.get("dailyWindowDays", 14))
FULL_EVERY = int(CFG.get("fullRefreshDays", 7))
SOCIAL_EVERY = int(CFG.get("socialEveryDays", 2))
LIMIT = 300
FULL = True
WB_PAUSE = 21                                           # аналитика WB: 3 запроса в минуту
STAT_PAUSE = 62                                         # статистика WB: 1 запрос в минуту на метод

ACCOUNTS = []
for team in CFG["teams"]:
    for a in team["accounts"]:
        ACCOUNTS.append(dict(a, team=team["name"],
                             start=max(START, dt.date.fromisoformat(a.get("start") or str(START))),
                             end=dt.date.fromisoformat(a["end"]) if a.get("end") else None))

ERRORS, DEBUG = [], []
SECRETS = []
for _k in ("APIFY_TOKEN", "YOUTUBE_API_KEY", "WB_TOKEN", "OZON_API_KEY", "OZON_CLIENT_ID"):
    if os.environ.get(_k):
        os.environ[_k] = os.environ[_k].strip()
        SECRETS.append(os.environ[_k])


def log(*a):
    print(*a, flush=True)


def fail(where, e):
    msg = f"{where}: {e}"
    for s in SECRETS:
        msg = msg.replace(s, "***")
    msg = msg[:300]
    ERRORS.append(msg)
    log("⚠️ ", msg)


def http(method, url, body=None, timeout=120, retries=2, headers=None, retry_codes=(500, 502, 503, 504)):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"} if body is not None else {}
    h.update(headers or {})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method=method),
                                        timeout=timeout) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else None
        except urllib.error.HTTPError as e:
            if e.code not in retry_codes or attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))
        except urllib.error.URLError:
            if attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))


def d(s):
    if s in (None, ""):
        return None
    try:
        if isinstance(s, (int, float)):
            return dt.datetime.fromtimestamp(s, MSK).date()
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(MSK).date()
    except Exception:
        try:
            return dt.date.fromisoformat(str(s)[:10])
        except Exception:
            return None


def title_of(s, n=80):
    lines = [l.strip() for l in (s or "").splitlines() if l.strip() and not l.strip().startswith("#")]
    s = lines[0] if lines else ""
    return (s[: n - 1] + "…") if len(s) > n else (s or "Ролик без описания")


CODE_RE = re.compile(r"WW\s*(\d{4,})", re.I)


def parse_codes(*texts):
    out = []
    for t in texts:
        for m in CODE_RE.finditer(t or ""):
            c = "WW" + m.group(1)
            if c not in out:
                out.append(c)
    return out


def since_of(acc):
    if FULL:
        return acc["start"]
    return max(acc["start"], TODAY - dt.timedelta(days=WINDOW_DAYS))


def ours(acc, pub):
    """Ролик наш, если опубликован в окне [start, end) аккаунта."""
    if pub is None:
        return True
    return pub >= acc["start"] and (acc["end"] is None or pub < acc["end"])


def video(acc, vid, url, text, pub, views):
    return dict(id=vid, platform=acc["platform"], team=acc["team"], account=acc["handle"],
                url=url, title=title_of(text), published=str(pub or SNAP), views=int(views or 0),
                codes=parse_codes(text))


# ───────────────────────── соцсети ─────────────────────────
def apify(actor, inp):
    tok = os.environ.get("APIFY_TOKEN")
    if not tok:
        raise RuntimeError("APIFY_TOKEN не задан в Secrets")
    base = "https://api.apify.com/v2"
    try:
        run = http("POST", f"{base}/acts/{actor}/runs?token={tok}", inp)["data"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Apify {actor}: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}")
    rid = run["id"]
    for _ in range(40):
        run = http("GET", f"{base}/actor-runs/{rid}?token={tok}&waitForFinish=60", timeout=90)["data"]
        if run["status"] in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
            break
    if run["status"] not in ("SUCCEEDED", "TIMED-OUT"):
        raise RuntimeError(f"Apify {actor}: запуск завершился со статусом {run['status']}")
    items = http("GET", f"{base}/datasets/{run['defaultDatasetId']}/items?token={tok}&clean=true&format=json")
    log(f"Apify {actor}: {len(items or [])} записей")
    return items or []


def collect_instagram(acc):
    items = apify("apify~instagram-scraper", {
        "directUrls": [f"https://www.instagram.com/{acc['handle']}/"],
        "resultsType": "posts", "resultsLimit": LIMIT,
        "onlyPostsNewerThan": str(since_of(acc)), "addParentData": False})
    out = []
    for x in items:
        views = x.get("videoPlayCount") or x.get("videoViewCount")
        if x.get("error") or views is None:
            continue
        pub = d(x.get("timestamp"))
        if not ours(acc, pub):
            continue
        out.append(video(acc, "ig_" + str(x.get("shortCode") or x.get("id")), x.get("url"),
                         x.get("caption"), pub, views))
    return out


def collect_tiktok(acc):
    items = apify("clockworks~tiktok-scraper", {
        "profiles": [acc["handle"]], "resultsPerPage": LIMIT, "oldestPostDate": str(since_of(acc)),
        "profileSorting": "latest", "shouldDownloadVideos": False, "shouldDownloadCovers": False,
        "shouldDownloadSubtitles": False, "shouldDownloadSlideshowImages": False})
    bad = [x.get("errorCode") or x.get("error") for x in items if x.get("errorCode") or x.get("playCount") is None]
    out = []
    for x in items:
        if x.get("errorCode") or x.get("playCount") is None:
            continue
        pub = d(x.get("createTimeISO") or x.get("createTime"))
        if not ours(acc, pub):
            continue
        out.append(video(acc, "tt_" + str(x.get("id")), x.get("webVideoUrl"), x.get("text"), pub, x["playCount"]))
    if not out and bad:
        raise RuntimeError(f"TikTok не отдал профиль: {bad[0]}")
    return out


def collect_vk(acc):
    h = acc["handle"]
    m = re.fullmatch(r"(id|club|public)(\d+)", h)
    author = (f"https://vk.com/clips{m.group(2)}" if m.group(1) == "id" else f"https://vk.com/clips-{m.group(2)}") \
        if m else f"https://vk.com/{h}"
    items = apify("automation-lab~vk-clips-scraper",
                  {"mode": "author", "authors": [author], "maxItems": 200 if FULL else 60})
    out = []
    for x in items:
        url = x.get("clipUrl") or x.get("url") or ""
        mm = re.search(r"(?:clip|video)(-?\d+)_(\d+)", url)
        if not mm or x.get("views") is None:
            continue
        pub = d(x.get("publishedAt"))
        if not ours(acc, pub):
            continue
        out.append(video(acc, f"vk_{mm.group(1)}_{mm.group(2)}", url, x.get("caption") or x.get("title"),
                         pub, x.get("views")))
    return out


def collect_youtube(acc):
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        raise RuntimeError("YOUTUBE_API_KEY не задан в Secrets")
    api = "https://www.googleapis.com/youtube/v3"
    h = acc["handle"].strip()
    q = f"id={h}" if h.startswith("UC") else f"forHandle={urllib.parse.quote(h)}"
    ch = http("GET", f"{api}/channels?part=contentDetails&{q}&key={key}")
    if not (ch or {}).get("items"):
        raise RuntimeError(f"канал {h} не найден")
    uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token, since = [], "", since_of(acc)
    for _ in range(8):
        pl = http("GET", f"{api}/playlistItems?part=contentDetails&maxResults=50&playlistId={uploads}&key={key}"
                         + (f"&pageToken={token}" if token else ""))
        stop = False
        for it in pl.get("items", []):
            pub = d(it["contentDetails"].get("videoPublishedAt"))
            if pub and pub < since:
                stop = True
                continue
            ids.append(it["contentDetails"]["videoId"])
        token = pl.get("nextPageToken")
        if stop or not token:
            break
    out = []
    for i in range(0, len(ids), 50):
        v = http("GET", f"{api}/videos?part=statistics,snippet&id={','.join(ids[i:i + 50])}&key={key}")
        for x in v.get("items", []):
            pub = d(x["snippet"].get("publishedAt"))
            if not ours(acc, pub):
                continue
            sn = x["snippet"]
            out.append(video(acc, "yt_" + x["id"], f"https://youtu.be/{x['id']}",
                             (sn.get("title") or "") + "\n" + (sn.get("description") or ""),
                             pub, x.get("statistics", {}).get("viewCount", 0)))
            out[-1]["title"] = title_of(sn.get("title"))
    return out


COLLECT = {"instagram": collect_instagram, "tiktok": collect_tiktok, "youtube": collect_youtube, "vk": collect_vk}


# ───────────────────────── WB ─────────────────────────
WB_LOG = []


def wb(method, url, body=None):
    """Запрос к WB с уважением к лимитам: при 429 ждём, сколько сказал WB (до 2 минут)."""
    tok = os.environ["WB_TOKEN"]
    for attempt in range(3):
        try:
            return http(method, url, body, headers={"Authorization": tok}, retries=1)
        except urllib.error.HTTPError as e:
            txt = e.read()[:300].decode("utf-8", "replace")
            if e.code == 429 and attempt < 2:
                wait = int(e.headers.get("X-Ratelimit-Retry") or e.headers.get("Retry-After") or 30)
                WB_LOG.append({"url": url.split("?")[0][-60:], "code": 429, "wait": wait})
                if wait > 130:
                    raise RuntimeError(f"WB лимит: ждать {wait} сек — продолжу в следующий запуск")
                time.sleep(wait + 2)
                continue
            raise RuntimeError(f"HTTP {e.code} {txt}")


def stat_pages(path, date_from):
    """statistics-api: заказы/продажи с даты (по дате изменения), постранично."""
    rows, frm = [], date_from
    for page in range(6):
        if page:
            time.sleep(STAT_PAUSE)
        j = wb("GET", f"https://statistics-api.wildberries.ru{path}?dateFrom={urllib.parse.quote(frm)}&flag=0") or []
        rows += j
        if len(j) < 80000:
            break
        frm = j[-1]["lastChangeDate"]
    return rows


def collect_wb_stats(raw):
    meta = raw.setdefault("wbMeta", {})

    def note(r):
        nm = str(r.get("nmId"))
        m = meta.setdefault(nm, {})
        for k_src, k in (("supplierArticle", "vendor"), ("subject", "subject"), ("brand", "brand"), ("category", "category")):
            if r.get(k_src):
                m[k] = r[k_src]
        return nm

    orders = stat_pages("/api/v1/supplier/orders", str(START))
    od = {}
    for r in orders:
        day = str(r.get("date", ""))[:10]
        if day < str(START):
            continue
        nm = note(r)
        a = od.setdefault(day, {}).setdefault(nm, [0, 0, 0, 0])
        a[0] += 1
        a[1] += round(r.get("priceWithDisc") or 0)
        if r.get("isCancel"):
            a[2] += 1
            a[3] += round(r.get("priceWithDisc") or 0)
    raw["wbOrders"] = od
    log(f"WB заказы: {len(orders)} строк")

    time.sleep(STAT_PAUSE)
    sales = stat_pages("/api/v1/supplier/sales", str(START))
    sd = {}
    for r in sales:
        day = str(r.get("date", ""))[:10]
        if day < str(START):
            continue
        nm = note(r)
        a = sd.setdefault(day, {}).setdefault(nm, [0, 0, 0, 0, 0])
        price, pay = round(r.get("priceWithDisc") or 0), round(r.get("forPay") or 0)
        if str(r.get("saleID", "")).startswith("R") or price < 0:
            a[3] += 1
            a[4] += abs(price)
        else:
            a[0] += 1
            a[1] += price
            a[2] += pay
    raw["wbSales"] = sd
    log(f"WB продажи: {len(sales)} строк")

    time.sleep(STAT_PAUSE)
    st = wb("GET", "https://statistics-api.wildberries.ru/api/v1/supplier/stocks?dateFrom=2019-06-20T00:00:00") or []
    stock = {}
    for r in st:
        nm = note(r)
        a = stock.setdefault(nm, [0, 0, 0])
        a[0] += r.get("quantity") or 0
        a[1] += r.get("inWayToClient") or 0
        a[2] += r.get("inWayFromClient") or 0
    raw["wbStocks"] = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "nm": stock}
    log(f"WB остатки: {len(stock)} карточек")


def funnel_products(start, end):
    res, off = [], 0
    while True:
        j = wb("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products",
               {"selectedPeriod": {"start": start, "end": end}, "limit": 1000, "offset": off})
        p = ((j or {}).get("data") or {}).get("products") or []
        res += p
        if len(p) < 1000:
            return res
        off += 1000
        time.sleep(WB_PAUSE)


def days_between(a, b):
    out, x = [], a
    while x <= b:
        out.append(x)
        x += dt.timedelta(days=1)
    return out


def collect_wb_funnel(raw):
    """Переходы/корзины/заказы по карточкам по дням."""
    meta = raw.setdefault("wbMeta", {})
    fd = raw.setdefault("funnelDays", {})
    if SNAP < START:
        return
    prods = funnel_products(str(START), str(SNAP))
    nms = []
    for it in prods:
        p = it.get("product") or {}
        nm = str(p.get("nmId"))
        st = ((it.get("statistic") or {}).get("selected") or {})
        m = meta.setdefault(nm, {})
        m.update({"title": p.get("title") or m.get("title", ""), "vendor": p.get("vendorCode") or m.get("vendor", ""),
                  "brand": p.get("brandName") or m.get("brand", "")})
        if st.get("avgPrice"):
            m["avgPrice"] = st["avgPrice"]
        if st.get("openCount") or st.get("orderCount") or st.get("cartCount"):
            nms.append(int(nm))
    raw["funnelTotal"] = {str((it.get("product") or {}).get("nmId")): [
        ((it.get("statistic") or {}).get("selected") or {}).get(k, 0)
        for k in ("openCount", "cartCount", "orderCount", "orderSum", "buyoutCount", "buyoutSum")] for it in prods}
    log(f"WB воронка: {len(prods)} карточек, с активностью {len(nms)}")
    if not nms:
        return
    # какие дни качать: отсутствующие + последние 7 (WB досчитывает задним числом)
    need = [x for x in days_between(START, SNAP) if str(x) not in fd or x > SNAP - dt.timedelta(days=7)]
    weeks = []
    for x in need:
        if not weeks or (x - weeks[-1][0]).days >= 7 or (x - weeks[-1][1]).days > 1:
            weeks.append([x, x])
        else:
            weeks[-1][1] = x
    used_history = True
    for a, b in weeks:
        got = {str(x): {} for x in days_between(a, b)}
        try:
            for i in range(0, len(nms), 20):
                time.sleep(WB_PAUSE)
                j = wb("POST", "https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products/history",
                       {"selectedPeriod": {"start": str(a), "end": str(b)}, "nmIds": nms[i:i + 20],
                        "skipDeletedNm": False, "aggregationLevel": "day"})
                items = j.get("data") if isinstance(j, dict) else j
                if isinstance(items, dict):
                    items = items.get("products") or items.get("items") or []
                for it in items or []:
                    nm = str((it.get("product") or {}).get("nmId") or it.get("nmId"))
                    for h in it.get("history") or []:
                        day = str(h.get("date", ""))[:10]
                        if day in got:
                            got[day][nm] = [h.get("openCount", 0), h.get("cartCount", 0), h.get("orderCount", 0),
                                            h.get("orderSum", 0), h.get("buyoutCount", 0), h.get("buyoutSum", 0)]
        except RuntimeError as e:
            used_history = False
            DEBUG.append({"funnelHistory": str(e)[:200]})
            break
        fd.update(got)
    if not used_history:
        # запасной путь: по одному дню через общий метод (только недостающие дни, не больше 40 за запуск)
        miss = [x for x in need if str(x) not in fd or x > SNAP - dt.timedelta(days=3)][:40]
        for x in miss:
            time.sleep(WB_PAUSE)
            row = {}
            for it in funnel_products(str(x), str(x)):
                p, st = it.get("product") or {}, ((it.get("statistic") or {}).get("selected") or {})
                if st.get("openCount") or st.get("orderCount") or st.get("cartCount"):
                    row[str(p.get("nmId"))] = [st.get(k, 0) for k in
                                               ("openCount", "cartCount", "orderCount", "orderSum", "buyoutCount", "buyoutSum")]
            fd[str(x)] = row
    raw["funnelMode"] = "history" if used_history else "days"
    log(f"WB воронка по дням: {len(fd)} дней ({raw['funnelMode']})")


def collect_wb_subs(raw):
    """Подменные артикулы WW…: по дням. Нужна подписка «Джем» в кабинете."""
    meta = raw.get("wbMeta", {})
    sd = raw.setdefault("subsDays", {})
    nms = sorted(int(n) for n, m in meta.items() if n.isdigit())
    if not nms or SNAP < START:
        return
    need = [x for x in days_between(START, SNAP) if str(x) not in sd or x > SNAP - dt.timedelta(days=3)]
    need = need[-45:]   # не больше 45 дней за запуск, остальное — в следующий
    url = "https://seller-analytics-api.wildberries.ru/api/v2/search-report/product/search-texts"
    for x in sorted(need, reverse=True):
        row = {}
        try:
            for i in range(0, len(nms), 50):
                time.sleep(WB_PAUSE)
                j = wb("POST", url, {"currentPeriod": {"start": str(x), "end": str(x)}, "nmIds": nms[i:i + 50],
                                     "topOrderBy": "openCard", "orderBy": {"field": "openCard", "mode": "desc"},
                                     "limit": 30, "includeSubstitutedSKUs": True, "includeSearchTexts": False})
                for it in ((j or {}).get("data") or {}).get("items") or []:
                    m = CODE_RE.search(it.get("text") or "")
                    if not m:
                        continue
                    code, nm = "WW" + m.group(1), str(it.get("nmId"))
                    cur = lambda v: (v or {}).get("current", 0) if isinstance(v, dict) else (v or 0)
                    a = row.setdefault(code, {}).setdefault(nm, [0, 0, 0])
                    a[0] += cur(it.get("openCard"))
                    a[1] += cur(it.get("addToCart"))
                    a[2] += cur(it.get("orders"))
        except RuntimeError as e:
            s = str(e)
            if "Jam" in s or "Джем" in s or "subscription" in s.lower():
                raw["subsAccess"] = "jam"
                fail("WB подменные", "нужна подписка «Джем» в кабинете WB — без неё WB не отдаёт статистику по подменным артикулам")
            else:
                fail("WB подменные", s)
            break
        sd[str(x)] = row
        raw["subsAccess"] = "ok"
    log(f"WB подменные: {len(sd)} дней")


# ───────────────────────── Ozon ─────────────────────────
OZ_METRICS = ["ordered_units", "revenue", "hits_view", "hits_tocart", "session_view",
              "delivered_units", "returns", "cancellations"]


def ozon(path, body):
    cid = os.environ.get("OZON_CLIENT_ID") or str(CFG.get("ozonClientId") or "")
    key = os.environ.get("OZON_API_KEY")
    for attempt in range(3):
        try:
            return http("POST", "https://api-seller.ozon.ru" + path, body, retries=1,
                        headers={"Client-Id": cid, "Api-Key": key})
        except urllib.error.HTTPError as e:
            txt = e.read()[:300].decode("utf-8", "replace")
            if e.code == 429 and attempt < 2:
                time.sleep(65)
                continue
            raise RuntimeError(f"HTTP {e.code} {txt}")


def collect_ozon(raw):
    """Ozon: заказы, выручка, просмотры, корзины по дням и товарам (аналитика продавца) + остатки."""
    if SNAP < START:
        return
    metrics = list(OZ_METRICS)
    rows, off = [], 0
    for page in range(20):
        body = {"date_from": str(START), "date_to": str(SNAP), "metrics": metrics,
                "dimension": ["day", "sku"], "limit": 1000, "offset": off}
        try:
            j = ozon("/v1/analytics/data", body)
        except RuntimeError as e:
            if page == 0 and metrics != ["ordered_units", "revenue"] and ("403" in str(e) or "400" in str(e)):
                DEBUG.append({"ozonMetrics": str(e)[:200]})
                metrics = ["ordered_units", "revenue"]      # без Premium доступны только базовые метрики
                time.sleep(65)
                continue
            raise
        data = ((j or {}).get("result") or {}).get("data") or []
        rows += data
        if len(data) < 1000:
            break
        off += 1000
        time.sleep(65)
    days, items = {}, raw.setdefault("ozItems", {})
    for r in rows:
        dims = r.get("dimensions") or []
        if len(dims) < 2:
            continue
        day, sku = str(dims[0].get("id"))[:10], str(dims[1].get("id"))
        items.setdefault(sku, {})["name"] = dims[1].get("name") or items.get(sku, {}).get("name", sku)
        vals = dict(zip(metrics, r.get("metrics") or []))
        days.setdefault(day, {})[sku] = [round(vals.get(k) or 0) for k in OZ_METRICS]
    raw["ozDays"] = days
    raw["ozMetrics"] = metrics
    log(f"Ozon: {len(rows)} строк, товаров {len(items)}, метрики: {', '.join(metrics)}")
    try:
        time.sleep(5)
        j = ozon("/v2/analytics/stock_on_warehouses", {"limit": 1000, "offset": 0, "warehouse_type": "ALL"})
        st = {}
        for r in ((j or {}).get("result") or {}).get("rows") or []:
            sku = str(r.get("sku"))
            st[sku] = st.get(sku, 0) + (r.get("free_to_sell_amount") or 0)
            if r.get("item_name"):
                items.setdefault(sku, {})["name"] = items.get(sku, {}).get("name") or r["item_name"]
            if r.get("item_code"):
                items.setdefault(sku, {})["code"] = r["item_code"]
        raw["ozStocks"] = st
    except Exception as e:
        DEBUG.append({"ozonStocks": str(e)[:200]})


# ───────────────────────── сборка data.json ─────────────────────────
def round_keep_total(xs):
    out, acc, prev = [], 0.0, 0
    for x in xs:
        acc += x
        r = round(acc)
        out.append(r - prev)
        prev = r
    return out


def build(raw):
    dates = [str(x) for x in days_between(START, max(SNAP, START))]
    idx = {s: i for i, s in enumerate(dates)}
    N = len(dates)
    videos = []
    for vid, v in raw.get("videos", {}).items():
        daily, prev, prev_s = [0.0] * N, None, None
        for s in sorted(v["snap"]):
            views = v["snap"][s]
            if prev is None:
                at = max(v["published"], dates[0])
                daily[idx.get(at, idx.get(s, N - 1))] += views
            else:
                inc = max(0, views - prev)
                gap = [x for x in dates if prev_s < x <= s]
                for x in gap or [s]:
                    if x in idx:
                        daily[idx[x]] += inc / max(1, len(gap))
            prev, prev_s = views, s
        videos.append(dict(id=vid, platform=v["platform"], team=v["team"], account=v["account"],
                           title=v["title"], url=v["url"], published=v["published"], codes=v.get("codes", []),
                           daily=round_keep_total(daily)))
    teams = [dict(name=t["name"], note=t.get("note", ""),
                  accounts=[dict(platform=a["platform"], handle=a["handle"],
                                 start=max(str(START), a.get("start") or str(START)), end=a.get("end") or "",
                                 note=a.get("note", "")) for a in t["accounts"]]) for t in CFG["teams"]]

    # WB: карточки
    meta, fd = raw.get("wbMeta", {}), raw.get("funnelDays", {})
    od, sd = raw.get("wbOrders", {}), raw.get("wbSales", {})
    stock = (raw.get("wbStocks") or {}).get("nm", {})
    nms = set(meta)
    cards = []
    for nm in sorted(nms):
        f = [fd.get(s, {}).get(nm, [0] * 6) for s in dates]
        o = [od.get(s, {}).get(nm, [0] * 4) for s in dates]
        s_ = [sd.get(s, {}).get(nm, [0] * 5) for s in dates]
        if not any(any(x) for x in f + o + s_) and not stock.get(nm):
            continue
        m = meta[nm]
        cards.append(dict(nm=nm, title=m.get("title") or m.get("subject") or nm, vendor=m.get("vendor", ""),
                          brand=m.get("brand", ""), subject=m.get("subject", ""),
                          f=[x[:4] for x in f], o=o, s=s_, stock=stock.get(nm, [0, 0, 0])))
    # средняя цена заказа карточки по дням → рубли подменных
    price = {}
    for c in cards:
        so = sum(x[2] for x in c["f"]) or sum(x[0] for x in c["o"])
        ss = sum(x[3] for x in c["f"]) or sum(x[1] for x in c["o"])
        price[c["nm"]] = ss / so if so else (meta.get(c["nm"], {}).get("avgPrice") or 0)
    subs_days = raw.get("subsDays", {})
    codes = {}
    for s, row in subs_days.items():
        if s not in idx:
            continue
        for code, per_nm in row.items():
            c = codes.setdefault(code, {"code": code, "nms": {}, "daily": [[0, 0, 0, 0] for _ in dates]})
            for nm, (o, k, n) in per_nm.items():
                c["nms"][nm] = c["nms"].get(nm, 0) + o
                day = c["daily"][idx[s]]
                day[0] += o; day[1] += k; day[2] += n
                day[3] += round(n * price.get(nm, 0))
    vid_codes = {}
    for v in videos:
        for c in v["codes"]:
            vid_codes.setdefault(c, []).append(v["id"])
    subs = []
    for code, c in codes.items():
        main = max(c["nms"], key=c["nms"].get) if c["nms"] else ""
        subs.append(dict(code=code, nm=main, nms=sorted(c["nms"], key=c["nms"].get, reverse=True),
                         daily=c["daily"], videos=len(vid_codes.get(code, []))))
    for code, ids in vid_codes.items():         # коды из роликов без переходов — тоже показываем
        if code not in codes:
            subs.append(dict(code=code, nm="", nms=[], daily=[[0, 0, 0, 0] for _ in dates], videos=len(ids)))
    oz_days, oz_items, oz_st = raw.get("ozDays", {}), raw.get("ozItems", {}), raw.get("ozStocks", {})
    oz = []
    for sku, it in oz_items.items():
        daily = [oz_days.get(s, {}).get(sku, [0] * 8) for s in dates]
        if any(any(x) for x in daily) or oz_st.get(sku):
            oz.append(dict(sku=sku, name=it.get("name", sku), code=it.get("code", ""), d=daily, stock=oz_st.get(sku)))
    ozout = dict(items=oz, metrics=raw.get("ozMetrics", []), on=bool(oz_days or oz_items))
    wbout = dict(cards=cards, subs=subs, subsAccess=raw.get("subsAccess", ""),
                 subsDays=len(subs_days), stocksAt=(raw.get("wbStocks") or {}).get("at", ""),
                 funnelMode=raw.get("funnelMode", ""))
    return {"updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "brand": CFG.get("brand", ""), "startDate": str(START), "dates": dates, "teams": teams,
            "videos": videos, "wb": wbout, "ozon": ozout, "errors": ERRORS, "debug": DEBUG + WB_LOG[-20:], "raw": raw}


def main():
    global FULL
    raw = {}
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, encoding="utf-8") as f:
                raw = json.load(f).get("raw", {})
        except Exception as e:
            fail("data.json", e)
    sched = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    if sched and raw.get("lastOk") == str(TODAY):
        log("Сегодня данные уже собраны — запасной запуск пропускаю")
        return
    seed = {}
    try:
        with open(os.path.join(ROOT, "seed.json"), encoding="utf-8") as f:
            seed = json.load(f)
    except Exception:
        pass
    vids = raw.setdefault("videos", {})
    last_full, last_social = raw.get("lastFull"), raw.get("lastSocial")
    social_due = (not sched or not last_social
                  or (TODAY - dt.date.fromisoformat(last_social)).days >= SOCIAL_EVERY)
    FULL = (os.environ.get("FULL_REFRESH") == "1" or not last_full
            or (TODAY - dt.date.fromisoformat(last_full)).days >= FULL_EVERY)
    log("Режим:", "полный прогон" if FULL else f"ролики за {WINDOW_DAYS} дн.",
        "| соцсети:", "да" if social_due else "нет (раз в %d дн.)" % SOCIAL_EVERY)

    ok_all, social_ok, social_got = True, True, 0
    for acc in ACCOUNTS:
        name = f"{acc['platform']} {acc['handle']}"
        if acc["platform"] != "youtube" and not social_due:
            continue
        if acc["end"] and since_of(acc) >= acc["end"]:
            DEBUG.append({"account": name, "skip": "аккаунт уже не наш, старые ролики обновятся при полном прогоне"})
            continue
        try:
            got = COLLECT[acc["platform"]](acc)
        except Exception as e:
            fail(name, e)
            DEBUG.append({"account": name, "fail": str(e)[:200]})
            ok_all = social_ok = False
            continue
        DEBUG.append({"account": name, "videos": len(got), "since": str(since_of(acc))})
        log(f"{name}: {len(got)} роликов с {since_of(acc)}")
        if acc["platform"] != "youtube":
            social_got += len(got)
        for v in got:
            new = v["id"] not in vids
            rec = vids.setdefault(v["id"], {"snap": {}})
            if new and v["id"] in seed:
                rec["snap"].update({s: n for s, n in seed[v["id"]].items() if s < str(SNAP)})
            rec.update({k: v[k] for k in ("platform", "team", "account", "url", "title", "published", "codes")})
            rec["snap"][str(SNAP)] = max(v["views"], rec["snap"].get(str(SNAP), 0))

    if os.environ.get("WB_TOKEN"):
        for name, fn in (("WB статистика", collect_wb_stats), ("WB воронка", collect_wb_funnel),
                         ("WB подменные", collect_wb_subs)):
            try:
                fn(raw)
            except Exception as e:
                fail(name, e)
                ok_all = False
    else:
        fail("WB", "WB_TOKEN не задан в Secrets")
    if os.environ.get("OZON_API_KEY"):
        try:
            collect_ozon(raw)
        except Exception as e:
            fail("Ozon", e)
            ok_all = False

    if social_due and social_got:
        raw["lastSocial"] = str(TODAY)
    if FULL and social_ok and social_due:
        raw["lastFull"] = str(TODAY)
    if ok_all:
        raw["lastOk"] = str(TODAY)
    out = build(raw)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Готово: {len(out['videos'])} роликов, карточек WB {len(out['wb']['cards'])}, "
        f"подменных {len(out['wb']['subs'])}, ошибок: {len(ERRORS)}")


if __name__ == "__main__":
    main()
    sys.exit(0)
