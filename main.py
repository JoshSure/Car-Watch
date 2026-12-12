#!/usr/bin/env python3
"""Japanese used-car watcher: Papera + Be Forward -> Telegram (CIF Mombasa pricing)."""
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
MAX_CIF_USD = 20_000       # CIF Mombasa price in USD; nothing above this is shown
MIN_HP = 160               # real horsepower (PS is converted to hp); unknown hp is rejected
# The sites list FOB (Japanese port). CIF Mombasa = FOB + sea freight + insurance.
# If a listing states a Mombasa CIF itself, that figure is used; otherwise it is estimated:
FREIGHT_TO_MOMBASA = 1_300   # USD, RoRo Japan -> Mombasa. Set this to your agent's current quote
INSURANCE_PCT = 0.01         # of FOB
SERVER_FOB_MAX = MAX_CIF_USD - 500   # loose FOB cap sent to the sites; exact CIF test is local
ALLOW_UNKNOWN_PRICE = False  # True = also alert on 'ASK' (price on request) cars
DEBUG_PRICE = True           # True = log up to 10 price-rejected cars per run (FOB, CIF, link); set False when done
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

# ---------------- HILL-CAPABILITY THRESHOLDS ----------------
# Applied after the hp check. A value stated on the listing is used first; gaps are
# filled from SPEC_TABLE below (approximate, by model). A spec that is KNOWN and fails
# rejects the car. A spec that stays UNKNOWN does not reject it (the alert gets a
# warning instead) unless REJECT_UNKNOWN_SPECS is True.
MIN_TORQUE_NM = 170              # petrol / naturally aspirated
MIN_TORQUE_NM_BOOSTED = 220      # diesel or turbo
MIN_HP_PER_TONNE = 90
MAX_KERB_WEIGHT_KG = 1500
KERB_CAP_BELOW_HP = 150          # the kerb cap only applies to engines under this hp; stronger
                                 # engines are judged by hp/tonne alone. Set to 9999 to apply
                                 # MAX_KERB_WEIGHT_KG to every car.
MIN_GROUND_CLEARANCE_MM = 160
PREFERRED_DRIVETRAIN = ["AWD", "4WD"]   # scoring bonus (AWD_BONUS), not a requirement; use REQUIRE_AWD for that
REJECT_UNKNOWN_SPECS = False     # True = reject cars whose torque/weight/clearance can't be found
PREFERRED_DRIVES = {{"AWD": "4WD", "4WD": "4WD", "4X4": "4WD", "2WD": "2WD", "FF": "2WD", "FR": "2WD"}
                    .get(d.upper(), d.upper()) for d in PREFERRED_DRIVETRAIN}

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
    price: str | None = None      # FOB as listed
    cif: int | None = None        # CIF Mombasa (listed or estimated)
    cif_src: str = ""
    hp: float | None = None       # horsepower (listed or estimated)
    hp_src: str = ""
    drive: str | None = None      # "4WD" / "2WD" / None (unknown)
    fuel: str | None = None       # "petrol" / "hybrid" / "diesel" / None
    torque_nm: float | None = None    # listed or estimated
    kerb_kg: float | None = None
    clearance_mm: float | None = None
    est_specs: set = field(default_factory=set)    # which of the three above are estimates
    spec_gaps: list = field(default_factory=list)  # which are still unknown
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


def parse_cif(text, fob):
    """CIF Mombasa if the page states one next to the word 'Mombasa'. Sanity-checked
    against FOB so a stray number can never be mistaken for it."""
    pv = price_value(fob)
    m = re.search(r"Mombasa\D{0,30}([\d,]{4,7})", text or "", re.I)
    if not (pv and m):
        return None
    v = int(m.group(1).replace(",", ""))
    return v if pv + 500 <= v <= pv + 3500 else None


def cif_mombasa(c):
    """(cif, source). Listed figure if present, else FOB + freight + insurance."""
    pv = price_value(c.price)
    if pv is None:
        return None, ""
    if c.cif and c.cif_src == "listed":
        return c.cif, "listed"
    return round(pv * (1 + INSURANCE_PCT) + FREIGHT_TO_MOMBASA), "est."


def parse_hp(text):
    """Power figure stated on the page, converted to hp. None if not stated."""
    m = re.search(r"\b(?:Max(?:imum)?\.?\s*)?(?:Engine\s*)?(?:Power|Output|Horse ?power)"
                  r"\s*[:\-]?\s*(\d{2,3})\s*(PS|HP|BHP|kW)\b", text or "", re.I)
    if not m:
        return None
    return int(m.group(1)) * {"ps": PS_TO_HP, "kw": 1.341}.get(m.group(2).lower(), 1.0)


# Used only when the page states no power figure. Japanese specs are in PS; 1 PS = 0.9863 hp.
# (title regex, cc from, cc to, fuel or None for any, PS, first model year or 0).
# FIRST MATCH WINS. Figures are approximate, from general knowledge: check them before
# relying on a borderline car. A car not matched here is rejected as "hp unknown".
PS_TO_HP = 0.9863
HP_TABLE = [
    (r"corolla ?cross",       1900, 2100, "petrol", 171, 0),
    (r"corolla ?cross",       1700, 1900, "hybrid", 122, 0),
    (r"rav ?4",               1900, 2100, "petrol", 171, 2019),
    (r"rav ?4",               1900, 2100, "petrol", 151, 0),
    (r"harrier",              1997, 2000, "petrol", 231, 0),    # 2.0 turbo (1998 cc)
    (r"harrier",              1900, 1996, "petrol", 171, 2020),
    (r"harrier",              1900, 1996, "petrol", 151, 0),
    (r"forester",             1997, 2000, "petrol", 280, 0),    # 2.0 XT turbo (1998 cc)
    (r"forester",             1700, 1850, "petrol", 177, 0),    # 1.8 turbo
    (r"forester",             1900, 1996, None,     148, 0),    # 2.0 NA / e-Boxer (1995 cc)
    (r"levorg",               1997, 2000, "petrol", 300, 0),    # 2.0 GT-S turbo
    (r"levorg",               1500, 1650, "petrol", 170, 0),    # 1.6 turbo
    (r"cx-?5",                2100, 2300, "diesel", 175, 0),    # 2.2 diesel
    (r"cx-?5",                1900, 2100, "petrol", 156, 0),
    (r"nx ?200t|is ?200t|rx ?200t", 1900, 2100, None, 238, 0),  # Lexus 2.0 turbo
    (r"ux ?200",              1900, 2000, "petrol", 171, 0),
    (r"x-?trail",             1900, 2100, None,     147, 0),
    (r"\b(xv|crosstrek)\b",   1900, 2100, None,     154, 0),
    (r"impreza",              1900, 2100, None,     154, 0),
    (r"prius|c-?hr|ct ?200h", 1700, 1850, "hybrid", 122, 0),
    (r"\brvr\b|outlander",    1700, 2100, None,     150, 0),
    (r"corolla|fielder|axio|premio|allion", 1500, 2100, None, 140, 0),
]


def estimate_hp(c):
    fuel = c.fuel or "petrol"
    for rx, lo, hi, f, ps, yf in HP_TABLE:
        if (re.search(rx, c.title or "", re.I) and c.cc and lo <= c.cc <= hi
                and (f is None or f == fuel) and (c.year or 0) >= yf):
            return ps * PS_TO_HP
    return None


# ---------------- torque / weight / clearance ----------------
def parse_torque(text):
    """Max torque stated on the page, in Nm (kgf-m is converted). None if not stated."""
    m = re.search(r"\b(?:Max(?:imum)?\.?\s*)?Torque\s*[:\-]?\s*(\d{2,3}(?:\.\d+)?)\s*"
                  r"(N[\s\u00b7.\-]?m|kgf?[\s\u00b7.\-]?m)\b", text or "", re.I)
    if not m:
        return None
    v = float(m.group(1)) * (1.0 if m.group(2)[0] in "Nn" else 9.80665)
    return v if 50 <= v <= 1000 else None


def parse_kerb(text):
    m = re.search(r"\b(?:Kerb|Curb|Vehicle)\s*(?:Weight|Mass)\s*[:\-]?\s*([\d,]{3,5})\s*kg\b",
                  text or "", re.I)
    if not m:
        return None
    v = int(m.group(1).replace(",", ""))
    return v if 600 <= v <= 3500 else None


def parse_clearance(text):
    m = re.search(r"\b(?:Ground|Road)\s*Clearance\s*[:\-]?\s*(\d{2,3})\s*mm\b", text or "", re.I)
    if not m:
        return None
    v = int(m.group(1))
    return v if 80 <= v <= 350 else None


def parse_specs(text, c):
    c.torque_nm, c.kerb_kg, c.clearance_mm = parse_torque(text), parse_kerb(text), parse_clearance(text)


# Used only for values the page does not state. Same matching rules as HP_TABLE
# (title regex, cc from, cc to, fuel or None, first model year or 0) then
# (torque Nm, kerb kg, ground clearance mm). FIRST MATCH WINS. Approximate figures from
# general knowledge: check them before relying on a borderline car. None = unknown
# (hybrids: engine torque alone is misleading, so it is left unknown).
SPEC_TABLE = [
    (r"corolla ?cross",       1900, 2100, "petrol", 0,    203, 1400, 161),
    (r"corolla ?cross",       1700, 1900, "hybrid", 0,    None, 1390, 161),
    (r"rav ?4",               1900, 2100, "petrol", 2019, 207, 1540, 190),
    (r"rav ?4",               1900, 2100, "petrol", 0,    193, 1500, 190),
    (r"harrier",              1997, 2000, "petrol", 0,    350, 1650, 195),
    (r"harrier",              1900, 1996, "petrol", 2020, 207, 1600, 195),
    (r"harrier",              1900, 1996, "petrol", 0,    193, 1570, 165),
    (r"forester",             1997, 2000, "petrol", 0,    350, 1540, 220),
    (r"forester",             1700, 1850, "petrol", 0,    300, 1560, 220),
    (r"forester",             1900, 1996, None,     0,    188, 1600, 220),
    (r"levorg",               1997, 2000, "petrol", 0,    400, 1560, 135),
    (r"levorg",               1500, 1650, "petrol", 0,    250, 1490, 135),
    (r"cx-?5",                2100, 2300, "diesel", 0,    420, 1650, 210),
    (r"cx-?5",                1900, 2100, "petrol", 0,    199, 1540, 210),
    (r"nx ?200t",             1900, 2100, None,     0,    350, 1750, 185),
    (r"rx ?200t",             1900, 2100, None,     0,    350, 1950, 200),
    (r"is ?200t",             1900, 2100, None,     0,    350, 1640, 130),
    (r"ux ?200",              1900, 2000, "petrol", 0,    205, 1540, 160),
    (r"x-?trail",             1900, 2100, None,     0,    207, 1480, 205),
    (r"\b(xv|crosstrek)\b",   1900, 2100, None,     0,    196, 1450, 200),
    (r"impreza",              1900, 2100, None,     0,    196, 1400, 135),
    (r"prius",                1700, 1850, "hybrid", 0,    None, 1380, 130),
    (r"c-?hr",                1700, 1850, "hybrid", 0,    None, 1400, 155),
    (r"ct ?200h",             1700, 1850, "hybrid", 0,    None, 1450, 125),
    (r"\brvr\b|outlander",    1700, 2100, None,     0,    195, 1420, 190),
    (r"corolla|fielder|axio|premio|allion", 1500, 2100, None, 0, 172, 1250, 140),
]


def fill_specs(c):
    """Fill torque / kerb weight / clearance the listing did not state from SPEC_TABLE."""
    fuel = c.fuel or "petrol"
    est = set()
    for rx, lo, hi, f, yf, tq, kg, cl in SPEC_TABLE:
        if (re.search(rx, c.title or "", re.I) and c.cc and lo <= c.cc <= hi
                and (f is None or f == fuel) and (c.year or 0) >= yf):
            for name, val in (("torque_nm", tq), ("kerb_kg", kg), ("clearance_mm", cl)):
                if getattr(c, name) is None and val is not None:
                    setattr(c, name, val)
                    est.add(name)
            break
    c.est_specs = est


def is_boosted(c):
    return c.fuel == "diesel" or bool(re.search(
        r"turbo|\b\d{3}t\b|\bXT\b|GT-?S|\bTSI\b|ecoboost", c.title or "", re.I))


def check_specs(c):
    """(reason, gaps). reason is '' if every KNOWN spec meets its threshold."""
    gaps = []
    need_tq = MIN_TORQUE_NM_BOOSTED if is_boosted(c) else MIN_TORQUE_NM
    if c.torque_nm is None:
        gaps.append("torque")
    elif c.torque_nm < need_tq:
        return "torque", gaps
    if c.clearance_mm is None:
        gaps.append("clearance")
    elif c.clearance_mm < MIN_GROUND_CLEARANCE_MM:
        return "clearance", gaps
    if c.kerb_kg is None:
        gaps.append("weight")
    else:
        if c.hp < KERB_CAP_BELOW_HP and c.kerb_kg > MAX_KERB_WEIGHT_KG:
            return "weight", gaps
        if c.hp / (c.kerb_kg / 1000) < MIN_HP_PER_TONNE:
            return "power/weight", gaps
    return "", gaps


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
    if c.drive in PREFERRED_DRIVES:
        pts += AWD_BONUS
        notes.append("4WD/AWD")
    pts += FUEL_SCORE.get(c.fuel or "", 0)
    if c.km is not None:
        pts += 1 if c.km <= 25_000 else 0.5 if c.km <= 40_000 else 0
    if c.cif and c.cif <= 0.7 * MAX_CIF_USD:
        pts += 1
        notes.append("well under budget (CIF)")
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
    cif, src = cif_mombasa(c)
    if cif is None:
        if not ALLOW_UNKNOWN_PRICE:
            return False, "price"
    elif cif > MAX_CIF_USD:
        return False, "price"
    else:
        c.cif, c.cif_src = cif, src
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
    if c.hp is None:
        c.hp, c.hp_src = estimate_hp(c), "est."
    if c.hp is None:
        return False, "hp unknown"
    if c.hp < MIN_HP:
        return False, "hp"
    fill_specs(c)
    why_spec, gaps = check_specs(c)
    if why_spec:
        return False, why_spec
    if gaps and REJECT_UNKNOWN_SPECS:
        return False, "specs unknown"
    c.spec_gaps = gaps
    if REQUIRE_RHD and not c.allow_lhd and c.steering and c.steering.lower() != "right":
        return False, "steering"
    if REQUIRE_AWD and c.drive != "4WD":
        return False, "drive"
    c.score, c.notes = score(c)
    if c.score < MIN_SCORE:
        return False, "low score"
    return True, ""


class PageNotFound(RuntimeError):
    """HTTP 404. Not retried: on page 2+ it just means the search has no more results."""


def get(url, params=None, tries=3):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=30,
                             headers={"User-Agent": UA, "Accept-Language": "en"})
            if r.status_code == 404:
                raise PageNotFound(f"404 {url}")
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            print(f"  GET failed ({e}), try {i+1}", file=sys.stderr)
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"could not fetch {url}")


def get_page(url, page, params=None):
    """get() for paged searches: a 404 on page 2+ means 'no more results' (returns None)."""
    try:
        return get(url, params)
    except PageNotFound:
        if page > 1:
            return None
        raise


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
        c.hp, c.hp_src = parse_hp(t), "listed"
        parse_specs(t, c)
        c.cif = parse_cif(t, c.price)
        c.cif_src = "listed" if c.cif else ""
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
                txt = get_page(BF_URL.format(yf=yf, pt=SERVER_FOB_MAX, vt=vt, page=p), p)
                if txt is None:
                    break   # no more pages
                page = parse_bf_page(BeautifulSoup(txt, "html.parser"))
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
                url = BF_MAKE_URL.format(mk=mk, yf=yf, steer=steer, pt=SERVER_FOB_MAX, page=p)
                txt = get_page(url, p)
                if txt is None:
                    break   # no more pages
                page = parse_bf_page(BeautifulSoup(txt, "html.parser"))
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
    c.hp, c.hp_src = parse_hp(text), "listed"
    parse_specs(text, c)
    c.cif = parse_cif(text, c.price)
    c.cif_src = "listed" if c.cif else ""
    return c


def papera_search(extra, pages):
    cy, _ = cutoff()
    found = {}
    for p in range(1, pages + 1):
        params = {"yf": cy, "cc_a": SERVER_CC_FROM, "cc_b": 2500, "mile": MAX_KM,
                  "pt": SERVER_FOB_MAX, "find": "Search", **extra}
        if p > 1:
            params["skip"] = p   # Papera's real pagination parameter (page 2 = skip=2)
        txt = get_page(PA_LIST, p, params)
        if txt is None:
            break   # no more pages
        soup = BeautifulSoup(txt, "html.parser")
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
        ok, why = passes(Car(**{**c.__dict__, "km": 0, "cc": MIN_CC, "hp": MIN_HP}))  # cheap pre-check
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

    def sp(name, val, unit):
        if val is None:
            return f"? {unit}"
        return f"{'~' if name in c.est_specs else ''}{val:,.0f} {unit}"
    pw = (f"{c.hp / (c.kerb_kg / 1000):.0f}" if c.kerb_kg else "?")
    specs = (f"\n{sp('torque_nm', c.torque_nm, 'Nm')} · {sp('kerb_kg', c.kerb_kg, 'kg')} · "
             f"{sp('clearance_mm', c.clearance_mm, 'mm clearance')} · {pw} hp/t")
    if c.spec_gaps:
        specs += f"\n⚠️ Unverified: {', '.join(c.spec_gaps)}"
    return (f"🚗 <b>{e(c.title)}</b> ({c.site}) · score {c.score:.1f}\n"
            f"Year {when} · {c.km:,} km · {c.cc:,} cc · {e(c.trans or '?')}\n"
            f"{e(c.drive or 'drive ?')} · {e(c.fuel or 'fuel ?')} · "
            f"{'~' if c.hp_src == 'est.' else ''}{c.hp:.0f} hp{why}{specs}\n"
            f"CIF Mombasa: {('$' + format(c.cif, ',') + ' (' + c.cif_src + ')') if c.cif else '?'}"
            f" · FOB {e(('$' + c.price) if c.price and c.price != 'ASK' else (c.price or '?'))}"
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
                if why == "price" and DEBUG_PRICE and reasons[why] <= 10:
                    est = cif_mombasa(c)[0]
                    print(f"  price? {c.title[:45]!r} | FOB {c.price!r} | CIF {est} | {c.url}")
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
