#!/usr/bin/env python3
"""Japanese used-car watcher: Papera + Be Forward -> Telegram."""
import html, json, os, re, sys, time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# ---------------- YOUR FILTERS ----------------
MAX_AGE_YEARS = 6          # from manufacture date
MAX_KM = 50_000
MIN_CC, MAX_CC = 1550, 2400
SERVER_CC_FROM = 1500      # site search uses its own dropdown steps; exact limit is applied locally
REQUIRE_RHD = True         # right-hand drive only
MAX_PRICE_USD = 20_000     # FOB price in USD; nothing above this is shown
ALLOW_UNKNOWN_PRICE = False  # True = also alert on 'ASK' (price on request) cars
# transmission: any (A/T or M/T)

# ---------------- HILLS / ECONOMY / VALUE (Kenya) ----------------
# Every car that passes the hard filters gets a score; only cars at or above
# MIN_SCORE are alerted, and the best ones are sent first.
MIN_SCORE = 4.0
REQUIRE_AWD = False        # True = 4WD/AWD only (unknown drive is then rejected)
# Non-Japanese makes: parts and mechanics are scarce and dear outside Nairobi.
EXCLUDE_MAKES = re.compile(
    r"\b(bmw|mercedes|benz|audi|volkswagen|vw|volvo|mini|land ?rover|range ?rover|"
    r"jaguar|porsche|peugeot|citroen|renault|fiat|alfa|jeep|chevrolet|ford|tesla)\b", re.I)
# Damage / condition words in the title.
EXCLUDE_CONDITION = re.compile(
    r"\b(accident|repaired|damaged?|flood(ed)?|salvage|non[- ]?runner|not running|"
    r"engine (problem|trouble))\b", re.I)
# (title regex, points, note). First match wins, so specific names go first.
# Points weigh ground clearance for murram/hills, parts & mechanics in Kenya,
# fuel economy and resale. Models not listed get UNKNOWN_MODEL_SCORE.
MODEL_TIERS = [
    (r"corolla ?cross", 5, "high clearance, Corolla parts"),
    (r"rav ?4", 5, "good clearance, parts everywhere"),
    (r"forester", 5, "AWD standard, high clearance"),
    (r"\b(xv|crosstrek)\b", 4, "AWD standard, good clearance"),
    (r"harrier", 4, "comfortable, pricier to run"),
    (r"cx-?5", 4, "strong on hills"),
    (r"x-?trail", 3, "roomy; CVT needs gentle use"),
    (r"c-?hr", 3, "economical, lowish clearance"),
    (r"cx-?30", 3, "economical, lowish clearance"),
    (r"\brvr\b", 3, "simple, decent clearance"),
    (r"cr-?v", 3, "roomy, hybrid needs specialist"),
    (r"impreza", 3, "AWD option, low clearance"),
    (r"prius", 3, "very economical, low clearance"),
    (r"corolla|fielder|axio|premio|allion", 3, "cheap parts, low clearance"),
    (r"lexus", 2, "Toyota underneath, dear parts"),
    (r"levorg|outlander|eclipse", 2, "turbo/PHEV, few specialists"),
]
UNKNOWN_MODEL_SCORE = 1
FUEL_SCORE = {"petrol": 0, "hybrid": 0.5, "diesel": -1}
AWD_BONUS = 2

MAX_PAGES = 3              # result pages scanned per site per run
MAX_DETAIL_FETCHES = 40    # Papera detail pages fetched per run
# Papera body types to search (trucks, pickups, vans, buses, ambulances are left out).
PAPERA_BODY_TYPES = ["SEDAN", "SUV", "HATCHBACK", "COUPE", "CONVERTIBLE",
                     "STATION WAGON", "MINI VAN"]
MAX_PAGES_PAPERA = 4       # result pages per body type (15 cars per page)
# Second safety net for both sites: skip any title containing these words.
EXCLUDE_TITLE = re.compile(
    r"\b(truck|pick ?up|hi-?lux|hiace|van|bus|ambulance|dump|crane|minicab|"
    r"hijet|town ?ace|lite ?ace|caravan|elf|canter|dyna|toyoace|bongo|porter|starex|county)\b", re.I)
STATE_FILE = Path("seen.json")
MAX_STATE = 20_000
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
# ----------------------------------------------


@dataclass
class Car:
    site: str
    ref: str
    title: str = ""
    url: str = ""
    year: int | None = None
    month: int | None = None
    km: int | None = None
    cc: int | None = None
    trans: str | None = None
    steering: str | None = None   # "Right" / "Left" / None (unknown)
    manu_year: int | None = None
    allow_lhd: bool = False
    price: str | None = None
    drive: str | None = None      # "4WD" / "2WD" / None (unknown)
    fuel: str | None = None       # "petrol" / "hybrid" / "diesel" / None
    score: float = 0.0
    notes: list = field(default_factory=list)

    @property
    def key(self):
        return f"{self.site}:{self.ref}"


def price_value(price):
    """'22,310' -> 22310; 'ASK' / None -> None."""
    if not price:
        return None
    m = re.search(r"\d[\d,]*", price)
    return int(m.group(0).replace(",", "")) if m else None


def cutoff():
    t = date.today()
    return t.year - MAX_AGE_YEARS, t.month


def parse_drive(text, title=""):
    """Labelled drive field first (avoids menu text), then the title."""
    m = re.search(r"\bDrive(?:\s*(?:Type|System|train))?\s*[:\-]?\s*(4WD|AWD|2WD|4x4|FF|FR)\b",
                  text or "", re.I)
    if not m:
        m = re.search(r"\b(4WD|AWD|4x4|2WD)\b", title or "", re.I)
    if not m:
        return None
    return "4WD" if m.group(1).upper() in ("4WD", "AWD", "4X4") else "2WD"


def parse_fuel(text, title=""):
    if re.search(r"hybrid|e-?power|phev", title or "", re.I):
        return "hybrid"
    m = re.search(r"\bFuel(?:\s*Type)?\s*[:\-]?\s*(Petrol|Gasoline|Diesel|Hybrid)", text or "", re.I)
    if not m:
        return None
    v = m.group(1).lower()
    return "petrol" if v == "gasoline" else v


def score(c: Car):
    t = c.title or ""
    pts, notes = UNKNOWN_MODEL_SCORE, []
    for rx, s, note in MODEL_TIERS:
        if re.search(rx, t, re.I):
            pts = s
            if note:
                notes.append(note)
            break
    if c.drive == "4WD":
        pts += AWD_BONUS
        notes.append("4WD/AWD")
    pts += FUEL_SCORE.get(c.fuel or "", 0)
    if c.km is not None:
        pts += 1 if c.km <= 25_000 else 0.5 if c.km <= 40_000 else 0
    pv = price_value(c.price)
    if pv and pv <= 0.7 * MAX_PRICE_USD:
        pts += 1
        notes.append("well under budget")
    if c.year and c.year >= cutoff()[0] + 3:
        pts += 0.5
    return pts, notes


def passes(c: Car):
    """Return (ok, reason). Unknown mileage/cc/year => reject (can't verify)."""
    cy, cm = cutoff()
    if EXCLUDE_TITLE.search(c.title or ""):
        return False, "body type"
    if EXCLUDE_MAKES.search(c.title or ""):
        return False, "make"
    if EXCLUDE_CONDITION.search(c.title or ""):
        return False, "condition"
    pv = price_value(c.price)
    if pv is None:
        if not ALLOW_UNKNOWN_PRICE:
            return False, "price"
    elif pv > MAX_PRICE_USD:
        return False, "price"
    if c.year is None:
        return False, "no year"
    if c.manu_year is not None and c.manu_year <= cy:
        return False, "too old (manufacture year)"
    if c.month:
        if (c.year, c.month) < (cy, cm):
            return False, "too old"
    elif c.year <= cy:   # year only: 2020 could be before cutoff month, so skip
        return False, "too old (year only)"
    if c.km is None or c.km > MAX_KM:
        return False, "mileage"
    if c.cc is None or not (MIN_CC <= c.cc <= MAX_CC):
        return False, "engine"
    if REQUIRE_RHD and not c.allow_lhd and c.steering and c.steering.lower() != "right":
        return False, "steering"
    if REQUIRE_AWD and c.drive != "4WD":
        return False, "drive"
    c.score, c.notes = score(c)
    if c.score < MIN_SCORE:
        return False, "low score"
    return True, ""


def get(url, params=None, tries=3):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=30,
                             headers={"User-Agent": UA, "Accept-Language": "en"})
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            print(f"  GET failed ({e}), try {i+1}", file=sys.stderr)
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"could not fetch {url}")


def num(s):
    return int(s.replace(",", "")) if s else None


# ---------------- Be Forward ----------------
# Server-side filters (all confirmed in Be Forward's own links): Japan stock,
# manufacture year from, right-hand drive, engine size, body type, newest first.
BF_URL = ("https://www.beforward.jp/stocklist/stock_country=47/mfg_year_from={yf}"
          "/steering=Right/cc_from=1500/cc_to=2500/fob_price_to={pt}/veh_type={vt}"
          "/sortkey=n/view_cnt=100/page={page}")
BF_BODY_TYPES = {"sedan": 4, "hatchback": 3, "suv": 6, "wagon": 5,
                 "coupe": 1, "convertible": 2, "mini van": 15}
MAX_PAGES_BF = 2

# Kia and Hyundai (Be Forward only; Papera does not stock them). Most of these
# cars are left-hand drive, stocked in Korea. With ALLOW_LHD_KOREAN = False only the
# few right-hand-drive ones (e.g. UK/Thailand/Japan stock) can alert.
BF_MAKES = {"kia": 313, "hyundai": 44}
ALLOW_LHD_KOREAN = False
BF_MAKE_URL = ("https://www.beforward.jp/stocklist/make={mk}/mfg_year_from={yf}{steer}"
               "/cc_from=1500/cc_to=2500/fob_price_to={pt}"
               "/sortkey=n/view_cnt=100/page={page}")


def parse_bf_page(soup):
    cars = {}
    for node in soup.find_all(string=re.compile(r"Ref No\.")):
        box = node.parent
        while box and not (re.search(r"Mileage", box.get_text(" "))
                           and box.get_text(" ").count("Ref No.") == 1):
            box = box.parent
            if box is None or box.name in ("body", "html"):
                box = None
                break
        if not box:
            continue
        t = box.get_text(" ", strip=True)
        if re.search(r"\bSOLD\b", t):
            continue
        m = re.search(r"Ref No\.?\s*([A-Z]{1,3}\d+)", t)
        if not m:
            continue
        g = lambda rx: (re.search(rx, t, re.I) or [None, None])[1]
        ym = re.search(r"Year\s*(\d{4})(?:\s*/\s*(\d{1,2}))?", t)
        links = box.find_all("a", href=re.compile(r"/id/\d+"))
        title = next((a.get_text(" ", strip=True) for a in links
                      if re.match(r"^\d{4}\s+\S", a.get_text(" ", strip=True))), m.group(1))
        c = Car(
            site="beforward", ref=m.group(1), title=title,
            url=urljoin("https://www.beforward.jp", links[0]["href"]) if links
                else "https://www.beforward.jp/",
            year=int(ym.group(1)) if ym else None,
            month=int(ym.group(2)) if ym and ym.group(2) else None,
            km=num(g(r"Mileage\s*([\d,]+)\s*km")),
            cc=num(g(r"Engine\s*([\d,]+)\s*cc")),
            trans=g(r"Trans\.?\s*(AT|MT|CVT|DCT)"),
            steering=g(r"Steering\s*(Right|Left)"),
            price=g(r"Price\s*\$\s*([\d,]+)"),
            drive=parse_drive(t, title),
            fuel=parse_fuel(t, title),
        )
        old = cars.get(c.ref)
        if old is None or (c.steering and not old.steering):
            cars[c.ref] = c
    return cars


def scrape_beforward(checked):
    yf = cutoff()[0]
    found, errors = {}, 0
    for name, vt in BF_BODY_TYPES.items():
        try:
            for p in range(1, MAX_PAGES_BF + 1):
                soup = BeautifulSoup(get(BF_URL.format(yf=yf, pt=MAX_PRICE_USD, vt=vt, page=p)), "html.parser")
                page = parse_bf_page(soup)
                time.sleep(1.5)
                new = {k: v for k, v in page.items() if k not in found}
                found.update(new)
                if not new:
                    break
        except RuntimeError:
            errors += 1
    if errors == len(BF_BODY_TYPES):
        raise RuntimeError("beforward unreachable")

    # Kia / Hyundai: searched by make, any stock country, all body types
    steer = "" if ALLOW_LHD_KOREAN else "/steering=Right"
    for name, mk in BF_MAKES.items():
        try:
            for p in range(1, MAX_PAGES_BF + 1):
                url = BF_MAKE_URL.format(mk=mk, yf=yf, steer=steer, pt=MAX_PRICE_USD, page=p)
                page = parse_bf_page(BeautifulSoup(get(url), "html.parser"))
                time.sleep(1.5)
                new = {k: v for k, v in page.items() if k not in found}
                for c in new.values():
                    c.allow_lhd = ALLOW_LHD_KOREAN
                found.update(new)
                if not new:
                    break
        except RuntimeError:
            print(f"  {name} search failed", file=sys.stderr)
    return list(found.values())


# ---------------- Papera ----------------
PA_LIST = "https://www.papera.com/list.php"
PA_DETAIL = "https://www.papera.com/detail.php?ref={ref}"


def parse_papera_detail(text, c: Car):
    g = lambda rx: (re.search(rx, text, re.I) or [None, None])[1]
    c.km = num(g(r"Mileage[^\d]{0,25}([\d,]+)\s*km"))
    c.cc = num(g(r"\bCC\b[^\d]{0,25}([\d,]{3,6})\s*cc"))
    my = g(r"Manu\.?\s*Year[^\d]{0,10}(\d{4})")
    c.manu_year = int(my) if my else None
    t = re.search(r"Transmission\s*([A-Z0-9 ]{0,4}?(?:A/?T|M/?T|CVT))", text, re.I)
    c.trans = t.group(1).strip() if t else None
    c.drive = parse_drive(text, c.title)
    c.fuel = parse_fuel(text, c.title)
    return c


def papera_search(extra, pages):
    cy, _ = cutoff()
    found = {}
    for p in range(1, pages + 1):
        params = {"yf": cy, "cc_a": SERVER_CC_FROM, "cc_b": 2500, "mile": MAX_KM,
                  "pt": MAX_PRICE_USD, "find": "Search", **extra}
        if p > 1:
            params["skip"] = p   # Papera's real pagination parameter (page 2 = skip=2)
        soup = BeautifulSoup(get(PA_LIST, params), "html.parser")
        before = len(found)
        for a in soup.find_all("a", href=re.compile(r"detail\.php\?ref=(\d+)")):
            ref = re.search(r"ref=(\d+)", a["href"]).group(1)
            if ref in found:
                continue
            box = a
            for _ in range(5):   # climb to the list item
                if box.parent and box.parent.name not in ("body", "html", "ul", "ol"):
                    box = box.parent
                else:
                    break
            t = box.get_text(" ", strip=True)
            if "SOLD OUT" in t.upper():
                continue
            ym = re.search(r"\b(20\d{2})(?:\.(\d{2}))?\b", t)
            h = box.find(["h3", "h2"])
            found[ref] = Car(
                site="papera", ref=ref,
                title=(h.get_text(" ", strip=True) if h else a.get_text(" ", strip=True)),
                url=PA_DETAIL.format(ref=ref),
                year=int(ym.group(1)) if ym else None,
                month=int(ym.group(2)) if ym and ym.group(2) else None,
                price=(re.search(r"FOB\s*(?:USD\s*)?([\d,]+|ASK)", t) or [None, None])[1],
            )
        time.sleep(1.5)
        if len(found) == before:
            break   # no more results
    return found


def scrape_papera(checked):
    found, errors = {}, 0
    for ct in PAPERA_BODY_TYPES:
        try:
            for ref, c in papera_search({"ct": ct}, MAX_PAGES_PAPERA).items():
                found.setdefault(ref, c)
        except RuntimeError:
            errors += 1
    if errors == len(PAPERA_BODY_TYPES):
        raise RuntimeError("papera unreachable")

    # Papera detail pages have no steering field; left-hand-drive stock is listed
    # separately, so collect those refs and exclude them.
    lhd, lhd_ok = set(), True
    try:
        lhd = set(papera_search({"left_hand": "YES"}, MAX_PAGES_PAPERA))
    except RuntimeError:
        lhd_ok = False

    out, fetched = [], 0
    for ref, c in found.items():
        if c.key in checked:
            continue
        if ref in lhd or re.search(r"\bLHD\b", c.title, re.I):
            checked[c.key] = "no"
            continue
        c.steering = "Right" if lhd_ok else None
        ok, why = passes(Car(**{**c.__dict__, "km": 0, "cc": MIN_CC}))  # cheap pre-check
        if why == "price":
            continue    # not cached: the price may drop later
        if not ok and (why.startswith("too old") or why in ("body type", "make", "condition")):
            checked[c.key] = "no"
            continue
        if fetched >= MAX_DETAIL_FETCHES:
            break
        try:
            text = BeautifulSoup(get(PA_DETAIL.format(ref=ref)), "html.parser").get_text(" ", strip=True)
        except RuntimeError:
            continue
        fetched += 1
        out.append(parse_papera_detail(text, c))
        time.sleep(1.5)
    return out


# ---------------- Telegram + state ----------------
def tg(text):
    if os.environ.get("DRY_RUN"):
        print("[DRY RUN]", text, "\n")
        return
    r = requests.post(
        f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendMessage",
        json={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
              "parse_mode": "HTML",
              "link_preview_options": {"is_disabled": True}}, timeout=30)
    r.raise_for_status()


def fmt(c: Car):
    e = html.escape
    when = f"{c.year}/{c.month:02d}" if c.month else str(c.year)
    warn = ("" if c.steering else "\n⚠️ Steering not confirmed, check the listing")
    if (c.steering or "").lower() == "left":
        warn = "\n⚠️ Left-hand drive"
    why = f"\n✅ {e(', '.join(c.notes))}" if c.notes else ""
    return (f"🚗 <b>{e(c.title)}</b> ({c.site}) · score {c.score:.1f}\n"
            f"Year {when} · {c.km:,} km · {c.cc:,} cc · {e(c.trans or '?')}\n"
            f"{e(c.drive or 'drive ?')} · {e(c.fuel or 'fuel ?')}{why}\n"
            f"Price: {e(('$' + c.price) if c.price and c.price != 'ASK' else (c.price or '?'))}"
            f"{warn}\n{c.url}")


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text()), False
    return {"checked": {}, "failing": {}}, True


def save_state(st):
    items = list(st["checked"].items())[-MAX_STATE:]
    st["checked"] = dict(items)
    STATE_FILE.write_text(json.dumps(st, indent=0))


def main():
    st, first_run = load_state()
    checked, failing = st["checked"], st["failing"]
    matches = []
    for name, fn in (("papera", scrape_papera), ("beforward", scrape_beforward)):
        try:
            cars = fn(checked)
            bad = False
            if name == "beforward" and not cars:
                bad = True   # parsed nothing: layout probably changed
        except Exception as e:
            print(f"{name} failed: {e}", file=sys.stderr)
            cars, bad = [], True
        if bad and not failing.get(name):
            tg(f"⚠️ Car bot: the {name} scraper returned nothing/failed. The site may have changed.")
        if not bad and failing.get(name):
            tg(f"✅ Car bot: {name} scraper is working again.")
        failing[name] = bad
        reasons, n_new = {}, 0
        for c in cars:
            if c.key in checked:
                continue
            n_new += 1
            ok, why = passes(c)
            if ok or why != "price":     # price rejections are re-checked next run
                checked[c.key] = "yes" if ok else "no"
            if ok:
                matches.append(c)
            else:
                reasons[why] = reasons.get(why, 0) + 1
        print(f"{name}: parsed {len(cars)}, new {n_new}, rejected {reasons}")

    matches.sort(key=lambda c: c.score, reverse=True)   # best first
    if first_run:
        tg(f"✅ Car bot is live. {len(matches)} cars match right now. "
           f"Showing the best 5, then you'll only get new ones.")
        matches = matches[:5]
    for c in matches:
        tg(fmt(c))
        time.sleep(0.5)
    print(f"done: {len(matches)} alerts")
    save_state(st)


if __name__ == "__main__":
    main()
