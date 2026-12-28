#!/usr/bin/env python3
"""Collect DOSM + peer-country data and build the Macro insight tab:
dist/insight.html (copied from app/insight.html) and dist/insight-data.js.

    pip install -r insight/requirements.txt
    python insight/build.py
"""
import csv
import datetime as dt
import io
import json
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from markitdown import MarkItDown

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache" / "insight"
DOSM_API = "https://api.data.gov.my/data-catalogue/?id={}&sort=date&limit=100000"
DOSM_FILE = "https://storage.dosm.gov.my/dashboards/{}.parquet"
MEI_PDF = "https://storage.dosm.gov.my/mei/mei_{}.pdf"
TRADE_PDF = "https://storage.dosm.gov.my/trade/trade_{}_headline_en.pdf"
BIS_ZIP = "https://data.bis.org/static/bulk/{}_csv_flat.zip"
WORLD_BANK = "https://api.worldbank.org/v2/country/{}/indicator/{}?format=json&date=2019:2030&per_page=500"

# ISO 2-letter code -> (ISO 3-letter code, name)
PEERS = {
    "MY": ("MYS", "Malaysia"), "ID": ("IDN", "Indonesia"), "TH": ("THA", "Thailand"),
    "PH": ("PHL", "Philippines"), "SG": ("SGP", "Singapore"), "VN": ("VNM", "Vietnam"),
    "CN": ("CHN", "China"), "KR": ("KOR", "South Korea"), "JP": ("JPN", "Japan"),
    "IN": ("IND", "India"), "US": ("USA", "United States"),
}

COMPONENTS = {
    "leading": ["Real money supply, M1", "Bursa Malaysia Industrial Index",
                "Real imports of semiconductors", "Real imports of other basic precious & non-ferrous metals",
                "Housing units approved", "Expected sales value, manufacturing", "New companies registered"],
    "coincident": ["Total employment, manufacturing", "Real salaries & wages, manufacturing",
                   "Industrial production index", "Real contributions, EPF",
                   "Capacity utilisation, manufacturing", "Volume index of retail trade"],
    "lagging": ["Unit labour cost, manufacturing", "New investment projects approved",
                "New vehicles registered", "Exports of natural gas & crude oil", "CPI for services"],
}
# English wording expected for each row, in table order, so a reordered table cannot be mislabelled.
KEYWORDS = {
    "leading": ["Money Supply", "Bursa", "Semi", "ferrous", "Housing", "Sales", "Companies"],
    "coincident": ["Employment", "Salaries", "Production Index", "EPF", "Capacity Utili", "Retail"],
    "lagging": ["Labour Cost", "Investment Projects", "Vehicles", "Crude Oil", "Services"],
}
MONTHS = ["Jan", "Feb", "Mac", "Apr", "Mei", "Jun", "Jul", "Ogos", "Sep", "Okt", "Nov", "Dis"]
NUM = r"-?\d+\.\d"


def get(url, timeout=180, ua="dosm-insight/0.1"):
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 3:  # api.data.gov.my limits requests per minute
                raise
            time.sleep(65)


def dosm(dataset):
    return json.loads(get(DOSM_API.format(dataset)))


def dosm_file(name):
    """OpenDOSM dashboard file (parquet): the services and construction series are not in the open API."""
    import pyarrow.parquet as pq  # imported here so the rest of the build still runs without it
    return pq.read_table(io.BytesIO(get(DOSM_FILE.format(name)))).to_pylist()


def month_label(ym):
    return dt.date(int(ym[:4]), int(ym[5:7]), 1).strftime("%b %Y")


def prev_month(ym, n=1):
    y, m = int(ym[:4]), int(ym[5:7]) - n
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y}-{m:02d}"


def pdf_text(pdf_bytes):
    """PDF to text with markitdown, with table pipes and rule rows removed so rows read as plain lines."""
    md = MarkItDown().convert_stream(io.BytesIO(pdf_bytes), file_extension=".pdf").text_content
    return "\n".join(line.replace("|", " ") for line in md.splitlines() if not re.fullmatch(r"[|\s:-]*-[|\s:-]*", line))


# ---------------------------------------------------------------- MEI report

def fetch_latest_mei():
    """Walk back from the current month to the newest published report (404 = not yet out)."""
    CACHE.mkdir(parents=True, exist_ok=True)
    ym = dt.date.today().strftime("%Y-%m")
    for _ in range(9):
        path = CACHE / f"mei_{ym}.pdf"
        if path.exists():
            return ym, path
        try:
            path.write_bytes(get(MEI_PDF.format(ym)))
            return ym, path
        except urllib.error.HTTPError as e:
            if e.code not in (403, 404):
                raise
        ym = prev_month(ym)
    raise RuntimeError("no MEI report found in the last 9 months")


def parse_series(text):
    """Table 4: monthly composite and diffusion indices since 2000."""
    rows, year, pending = {}, None, None
    row_re = re.compile(rf"^\s*([A-Za-z]+)/[A-Za-z]+\s+((?:{NUM}\s+){{7}}{NUM})\s*$")
    for line in text.splitlines():
        y = re.match(r"^\s*(20\d\d)\s*$", line)
        if y:
            year = int(y.group(1))
            continue
        # a table break can leave the month label alone on one line and its eight values on the next
        label = re.match(r"^\s*([A-Za-z]+/[A-Za-z]+)\s*$", line)
        if label:
            pending = label.group(1)
            continue
        if pending:
            if not line.strip():
                continue
            if re.match(r"^\s*-?\d", line):
                line = f"{pending} {line}"
            pending = None
        m = row_re.match(line)
        if m and year and m.group(1) in MONTHS:
            v = [float(x) for x in m.group(2).split()]
            rows[f"{year}-{MONTHS.index(m.group(1)) + 1:02d}"] = {
                "leading": v[0], "leading_yoy": v[1], "coincident": v[2], "coincident_yoy": v[3],
                "lagging": v[4], "lagging_yoy": v[5], "leading_diffusion": v[6], "coincident_diffusion": v[7],
            }
    return rows


def parse_contributions(text):
    """Tables 1-3: each component's contribution (percentage points) for the last three months."""
    out = {}
    for key, table in (("leading", 1), ("coincident", 2), ("lagging", 3)):
        block = re.search(rf"Table {table}: Contribution(.*?)(?:Table {table + 1}: Contribution|Chart 1:)",
                          text, re.S)
        if not block:
            raise RuntimeError(f"Table {table} not found - report layout changed")
        triples = re.findall(rf"({NUM})[ \t]+({NUM})[ \t]+({NUM})", block.group(1))
        names = COMPONENTS[key]
        pos = 0
        for word in KEYWORDS[key]:
            pos = block.group(1).find(word, pos)
            if pos < 0:
                raise RuntimeError(f"Table {table}: '{word}' missing or out of order - report layout changed")
        if len(triples) != len(names) + 1:
            raise RuntimeError(f"Table {table}: expected {len(names) + 1} rows, got {len(triples)}")
        rows = [{"name": n, "values": [float(x) for x in t]} for n, t in zip(names, triples)]
        total = [float(x) for x in triples[-1]]
        for i in range(3):  # guards against a silently shifted table
            if abs(sum(r["values"][i] for r in rows) - total[i]) > 0.35:
                raise RuntimeError(f"Table {table}: components do not add up to the total")
        out[key] = {"rows": rows, "total": total}
    return out


def read_mei():
    ym, path = fetch_latest_mei()
    text = pdf_text(path.read_bytes())
    series = parse_series(text)
    if ym not in series:
        raise RuntimeError(f"Table 4 has no row for {ym} - report layout changed")
    last = int(ym[:4]) * 12 + int(ym[5:7])
    expected = last - 2000 * 12  # every month from Jan 2000 to the report month
    if len(series) != expected:
        raise RuntimeError(f"Table 4: read {len(series)} months, expected {expected} - report layout changed")
    smooth = re.search(r"remained\s+(above|below)\s+the\s+trend\s+line\s+at\s+(\d+\.\d)", text)
    if not smooth:
        print("WARNING: smoothed leading index sentence not found; Outlook card skipped")
    semi = re.search(r"(\d+\.\d)\s+per\s+cent\s+(rise|increase|decline|decrease)\s+in\s+"
                     r"Real\s+Imports\s+of\s+Semi", text)
    if not semi:
        print("WARNING: semiconductor sentence not found; semiconductor card skipped")
    return {
        "semi_yoy": float(semi.group(1)) * (-1 if semi.group(2) in ("decline", "decrease") else 1) if semi else None,
        "month": ym, "url": MEI_PDF.format(ym), "series": series,
        "months3": [prev_month(ym, 2), prev_month(ym, 1), ym],
        "contrib": parse_contributions(text),
        "smoothed": float(smooth.group(2)) if smooth else None,
    }


# ---------------------------------------------------------------- trade release

def read_trade_release(ym, exports_bn):
    """E&E exports and the seasonally adjusted monthly change from the headline bulletin.

    Returns None (card keeps its API-only text) if the bulletin is missing or does not agree with the API.
    """
    try:
        text = pdf_text(get(TRADE_PDF.format(ym)))
    except urllib.error.HTTPError as e:
        if e.code not in (403, 404):
            raise
        print(f"WARNING: no trade bulletin for {ym}; E&E line skipped")
        return None

    def row(label):  # year-ago, previous month, this month (RM million), share, change, change %
        m = re.search(label + r"\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+" + NUM + r"\s+[\d,.()-]+\s+\(?(\d+\.\d)",
                      text)
        return [float(x.replace(",", "")) for x in m.groups()] if m else None

    total, ee = row(r"Total\s+Exports"), row(r"Electrical\s+&\s+Electronic\s+Products\s+\(E&E\)")
    if not total or not ee or abs(total[2] / 1000 - exports_bn) > 0.5:
        print("WARNING: trade bulletin table not read or differs from the API; E&E line skipped")
        return None
    # The bulletin's two columns come out on shared lines: the sentence finishes on the line after it starts.
    # Its closing level must be close to the month's exports, so a neighbouring column's figure is not taken.
    sa = re.search(r"seasonally\s+adjusted\s+terms,\s+exports[^\n]*?\n?[^\n]*?(increased|decreased)\s+by\s+"
                   r"(\d+\.\d)\s+per\s+cent\s+to\s+RM(\d+\.\d)\s+billion", text)
    if sa and abs(float(sa.group(3)) / exports_bn - 1) > 0.15:
        sa = None
    if not sa:
        print("WARNING: seasonally adjusted sentence not found in trade bulletin")
    return {
        "url": TRADE_PDF.format(ym),
        "ee": ee[2] / 1000, "ee_base": ee[0] / 1000,
        "ee_share": ee[2] / total[2] * 100,
        "ee_of_rise": (ee[2] - ee[0]) / (total[2] - total[0]) * 100 if total[2] > total[0] else None,
        "sa_mom": float(sa.group(2)) * (-1 if sa.group(1) == "decreased" else 1) if sa else None,
    }


# ---------------------------------------------------------------- DOSM API

# What each series measures. A price index, a volume (quantity) index and a value series answer different
# questions, so the page labels the type and never ranks their levels against each other.
# (id, sector, label, type, frequency, mode) - mode "growth": figure is year-on-year %, "rate": a level in %.
INDICATORS = [
    ("gdp", "Output", "Real GDP", "real", "Q", "growth"),
    ("ipi", "Industry", "Industrial production (IPI)", "volume", "M", "growth"),
    ("iowrt", "Trade", "Wholesale & retail trade", "volume", "M", "growth"),
    ("services", "Services", "Services sector revenue", "value", "Q", "growth"),
    ("construction", "Construction", "Construction work done", "value", "Q", "growth"),
    ("cpi", "Prices", "Consumer prices (CPI)", "price", "M", "growth"),
    ("ppi", "Prices", "Producer prices (PPI)", "price", "M", "growth"),
    ("unemployment", "Labour", "Unemployment rate", "rate", "M", "rate"),
]

def read_dosm():
    cpi = [r for r in dosm("cpi_headline_inflation") if r["division"] == "overall"]
    food = [r for r in dosm("cpi_headline") if r["division"] == "01"]  # division 01: food and non-alcoholic beverages (index level)
    lfs = dosm("lfs_month")
    ipi = [r for r in dosm("ipi") if r["series"] == "growth_yoy"]
    trade = {r["date"][:7]: r for r in dosm("trade_headline") if r["series"] == "abs"}
    pts = lambda rows, field: sorted([str(r["date"])[:7], round(r[field], 3)] for r in rows if r.get(field) is not None)
    gdp = [r for r in dosm("gdp_qtr_real") if r["series"] == "growth_yoy"]
    ppi = [r for r in dosm("ppi") if r["series"] == "growth_yoy"]
    iowrt = [r for r in dosm("iowrt") if r["series"] == "growth_yoy"]
    services = [r for r in dosm_file("services_timeseries") if r["sector"] == "overall" and r["chart_type"] == "growth_yoy"]
    construction = [r for r in dosm_file("construction_timeseries") if r["chart_type"] == "growth_yoy"]
    return {
        "cpi": pts(cpi, "inflation_yoy"),
        "cpi_food_index": pts(food, "index"),
        "unemployment": pts(lfs, "u_rate"),
        "ipi": pts(ipi, "index"),
        "gdp": pts(gdp, "value"),
        "ppi": pts(ppi, "index"),
        "iowrt": pts(iowrt, "volume"),
        "services": pts(services, "revenue"),
        "construction": pts(construction, "value"),
        "exports": [[m, round(r["exports"] / 1e9, 3)] for m, r in sorted(trade.items())],
        "imports": [[m, round(r["imports"] / 1e9, 3)] for m, r in sorted(trade.items())],
    }


# ---------------------------------------------------------------- shop prices (ManaMurah)

# ManaMurah is an independent project summarising KPDN PriceCatcher. Its terms allow quoting with credit and a link back,
# and querying through its MCP-backed API within rate limits, but not scraping its pages. So only its documented API
# (https://manamurah.com/llms.txt) is used, a handful of calls a day, five seconds apart as its robots.txt asks.
MM_API = "https://manamurah.com/api/v2/mcp/{}"
MM_UA = "tanya-data-insight/0.1 (+https://github.com/booluckgmie/tanya-data; credits ManaMurah)"
CATEGORY_EN = {
    "BUAH-BUAHAN": "Fruit", "BAWANG": "Onions and garlic", "BAHAN LAUT": "Fresh seafood", "DAGING": "Meat", "HASIL LAUT KERING": "Dried seafood",
    "PENJAGAAN DIRI": "Personal care", "UBI KENTANG": "Potatoes", "IKAN DALAM TIN": "Canned fish", "SUSU BAYI": "Infant milk", "BERAS": "Rice",
    "MENTEGA": "Butter", "AYAM": "Chicken", "TERSEDIA MINUM": "Ready-to-drink", "SAPUAN (SPREADS)": "Spreads", "MAKANAN BAYI": "Baby food",
    "IKAN DARAT": "Freshwater fish", "GULA": "Sugar", "TEPUNG": "Flour", "MINYAK DAN LEMAK": "Cooking oil and fats", "MI SEGERA": "Instant noodles",
    "KACANG": "Nuts and pulses", "REMPAH RATUS (BERBUNGKUS)": "Packaged spices", "REMPAH RATUS (TIDAK BERBUNGKUS)": "Loose spices",
    "KICAP DAN SOS": "Soy and sauces", "BAHAN-BAHAN MINUMAN": "Drink ingredients", "SANTAN (KOTAK)": "Coconut milk", "PENJAGAAN RUMAH": "Household care",
    "KRIMER DAN SUSU TEPUNG": "Creamer and milk powder", "MEE/KUETIAU": "Noodles", "SAYUR-SAYURAN": "Vegetables", "CILI KERING": "Dried chilli",
    "KELAPA": "Coconut", "TELUR": "Eggs", "BIHUN": "Vermicelli",
}


def mm(tool, **params):
    time.sleep(5)  # ManaMurah's robots.txt asks for a 5 second crawl delay
    q = urllib.parse.urlencode(params)
    return json.loads(get(MM_API.format(tool) + ("?" + q if q else ""), timeout=60, ua=MM_UA))


def read_prices():
    """Category price change, biggest movers, Semenanjung-Borneo gaps and shop coverage from ManaMurah's public API."""
    cats, period = {}, {}
    for months in (1, 3, 6, 12):
        d = mm("category_trends", months=months, scope="national")
        period[str(months)] = d["period"]
        cats[str(months)] = [{
            "category": c["category"], "name": CATEGORY_EN.get(c["category"], c["category"].title()), "items": c["item_count"],
            "pct": c["avg_pct_change"],
            "riser": {"name": c["top_riser"]["item_name"], "pct": c["top_riser"]["pct_change"]} if c.get("top_riser") else None,
            "faller": {"name": c["top_faller"]["item_name"], "pct": c["top_faller"]["pct_change"]} if c.get("top_faller") else None,
        } for c in d["categories"]]
    mv = mm("top_movers", period="monthly", limit=8)
    row = lambda r: {"name": r["item_name"], "unit": r["unit"], "category": r["category"], "prev": r["prev_price"], "now": r["current_price"],
                     "pct": r["pct_change"], "yoy": r.get("yoy_pct"), "shops": r["premise_count"]}
    gap = mm("region_gap", period="monthly", limit=8)
    grow = lambda r: {"name": r["item_name"], "unit": r["unit"], "category": r["category"], "semenanjung": r["semenanjung_price"],
                      "borneo": r["borneo_price"], "pct": r["gap_pct"], "semenanjung_shops": r["semenanjung_premises"], "borneo_shops": r["borneo_premises"]}
    chains = mm("list_chains")["chains"]
    by_type = {}
    for c in chains:
        t = by_type.setdefault(c["chain_type"], {"chains": 0, "premises": 0})
        t["chains"] += 1
        t["premises"] += c["premise_count"]
    return {
        "source": "ManaMurah (manamurah.com), from KPDN PriceCatcher", "url": "https://manamurah.com/dataviz", "api": "https://manamurah.com/llms.txt",
        "period": period, "categories": cats,
        "movers": {"month": mv.get("monthdate"), "since": mv.get("comparison_monthdate"),
                   "risers": [row(r) for r in mv["risers"]], "fallers": [row(r) for r in mv["fallers"]]},
        "region": {"month": gap.get("monthdate"), "borneo": [grow(r) for r in gap["borneo_pricier"]], "semenanjung": [grow(r) for r in gap["semenanjung_pricier"]]},
        "chains": {"count": len(chains), "premises": sum(c["premise_count"] for c in chains), "by_type": by_type},
    }


NON_FOOD = {"PENJAGAAN DIRI", "PENJAGAAN RUMAH"}  # personal care and household care are in PriceCatcher but not in CPI food


def shop_vs_cpi(prices, food_index):
    """Shop-price change against CPI food over the same 1, 3, 6 and 12 months.

    Shop figure: average of the per-category average item price changes, weighted by items in each food category.
    CPI figure: change in the division 01 index from N months before its latest month. The two end a few weeks apart
    and are built differently (the CPI weights goods by household spending), so they are shown side by side, not netted.
    """
    idx = dict(food_index)
    last = max(idx)
    rows = []
    for n in (1, 3, 6, 12):
        cats = [c for c in prices["categories"][str(n)] if c["category"] not in NON_FOOD]
        items = sum(c["items"] for c in cats)
        base = idx.get(prev_month(last, n))
        if not items or not base:
            continue
        rows.append({"months": n, "shop": round(sum(c["pct"] * c["items"] for c in cats) / items, 2),
                     "cpi": round((idx[last] / base - 1) * 100, 2), "items": items})
    return {"cpi_month": last, "shop_to": prices["period"]["12"]["to_weekdate"], "rows": rows}


def prices_insights(p):
    out = []
    src = "ManaMurah, from KPDN PriceCatcher"
    cats = [c for c in p["categories"]["12"] if c["items"] >= 3]
    if len(cats) >= 3:
        top, low = max(cats, key=lambda c: c["pct"]), min(cats, key=lambda c: c["pct"])
        out.append(card("Shop prices", f"Over 12 months {top['name'].lower()} rose most ({top['pct']:+.1f}%) and {low['name'].lower()} fell most ({low['pct']:+.1f}%)",
                        f"Plain average of item price changes within each category, {len(cats)} categories with at least 3 items, to {p['period']['12']['to_weekdate']}. "
                        "Not a basket cost and not weighted by what households buy. Check against CPI before drawing a conclusion.",
                        src + ", category trends", "warn" if top["pct"] >= 5 else "info"))
    v = p.get("vs_cpi")
    if v and v["rows"]:
        r = next((x for x in v["rows"] if x["months"] == 12), v["rows"][-1])
        gap = r["shop"] - r["cpi"]
        out.append(card("Shop prices", f"Over {r['months']} months shop prices of food moved {r['shop']:+.1f}%, CPI food {r['cpi']:+.1f}%",
                        f"Shop figure: plain average of {r['items']} food items' price changes (ManaMurah). CPI food: DOSM division 01, to {month_label(v['cpi_month'])}. "
                        "They are built differently (CPI weights goods by household spending) and end a few weeks apart, so read the gap of "
                        f"{gap:+.1f} points as a hint, not a measurement.", src + " and DOSM CPI", "warn" if abs(gap) >= 3 else "info"))
    big = [r for r in p["movers"]["risers"] if r["shops"] >= 30]
    if big:
        r = big[0]
        out.append(card("Shop prices", f"{r['name'].title()} up {r['pct']:.0f}% in {month_label(p['movers']['month'][:7])} on the month",
                        f"RM{r['prev']:.2f} to RM{r['now']:.2f} per {r['unit']}, average of {r['shops']} shops" + (f"; {r['yoy']:+.0f}% on the year." if r.get("yoy") is not None else "."),
                        src + ", top movers", "warn"))
    gaps = [r for r in p["region"]["borneo"] if r["semenanjung_shops"] >= 30 and r["borneo_shops"] >= 30]
    if gaps:
        r = gaps[0]
        out.append(card("Shop prices", f"{r['name'].title()} costs {r['pct']:.0f}% more in Borneo than in Semenanjung",
                        f"RM{r['borneo']:.2f} against RM{r['semenanjung']:.2f} per {r['unit']} in {month_label(p['region']['month'][:7])}, from {r['borneo_shops']} and {r['semenanjung_shops']} shops.",
                        src + ", region gap"))
    return out


# ---------------------------------------------------------------- peers

def bis(flow, unit_prefix=None):
    zf = zipfile.ZipFile(io.BytesIO(get(BIS_ZIP.format(flow), timeout=300)))
    reader = csv.reader(io.TextIOWrapper(zf.open(zf.namelist()[0]), encoding="utf-8-sig"))
    col = {c.split(":")[0]: i for i, c in enumerate(next(reader))}
    out = {}
    for row in reader:
        area = row[col["REF_AREA"]].split(":")[0]
        if area not in PEERS or not row[col["FREQ"]].startswith("M"):
            continue
        if unit_prefix and not row[col["UNIT_MEASURE"]].startswith(unit_prefix):
            continue
        month, value = row[col["TIME_PERIOD"]], row[col["OBS_VALUE"]]
        if month >= "2019-01" and value not in ("", "NaN"):
            out.setdefault(area, []).append([month, round(float(value), 3)])
    return {k: sorted(v) for k, v in out.items()}


def world_bank(indicator):
    iso3 = ";".join(v[0] for v in PEERS.values())
    _, rows = json.loads(get(WORLD_BANK.format(iso3, indicator)))
    by_iso3 = {v[0]: code for code, v in PEERS.items()}
    out = {}
    for r in rows:
        if r["value"] is not None:
            out.setdefault(by_iso3[r["countryiso3code"]], {})[r["date"]] = round(r["value"], 2)
    return out


def read_peers():
    return {
        "names": {k: v[1] for k, v in PEERS.items()},
        "cpi": bis("WS_LONG_CPI", "771"),  # 771 = year-on-year change, %
        "policy_rate": bis("WS_CBPOL"),
        "gdp": world_bank("NY.GDP.MKTP.KD.ZG"),
        "unemployment": world_bank("SL.UEM.TOTL.ZS"),  # ILO modelled estimate, comparable across countries
    }


# ---------------------------------------------------------------- insights

def card(topic, title, detail, source, tone="info"):
    return {"topic": topic, "title": title, "detail": detail, "source": source, "tone": tone}


def mei_insights(mei):
    s, m = mei["series"], mei["month"]
    cur, prv, ago = s[m], s[prev_month(m)], s[prev_month(m, 12)]
    src = f"MEI report {month_label(m)}"
    out = []

    if abs(cur["leading_yoy"] - prv["leading_yoy"]) >= 0.5:
        slowed = cur["leading_yoy"] < prv["leading_yoy"]
        detail = f"Index {cur['leading']} vs {prv['leading']} in {month_label(prev_month(m))}."
        base_jump = (ago["leading"] / s[prev_month(m, 13)]["leading"] - 1) * 100
        if slowed and cur["leading"] >= prv["leading"] and base_jump >= 0.8:
            detail += (f" The index did not fall: a year earlier it jumped {base_jump:.1f}% in one month, "
                       "so the slowdown is mostly a high base.")
        out.append(card("Leading index",
                        f"Annual growth {'slowed' if slowed else 'picked up'} from {prv['leading_yoy']}% to {cur['leading_yoy']}%",
                        detail, src + ", Table 4", "warn" if slowed else "good"))

    rows = mei["contrib"]["leading"]["rows"]
    total = mei["contrib"]["leading"]["total"][2]
    up = [r for r in rows if r["values"][2] > 0]
    down = [r for r in rows if r["values"][2] < 0]
    for key, name, table in (("leading", "Leading", 1), ("coincident", "Coincident", 2), ("lagging", "Lagging", 3)):
        part = mei["contrib"][key]
        change = part["total"][2]
        top = max(part["rows"], key=lambda r: r["values"][2])
        if change > 0 and top["values"][2] > change:
            drag = min(part["rows"], key=lambda r: r["values"][2])
            out.append(card(f"{name} index", f"{name} index {change:+.1f}% on the month rests on one component",
                            f"{top['name']} contributed {top['values'][2]:+.1f} pts. Without it the change would be about "
                            f"{change - top['values'][2]:+.1f}%. Largest offset: {drag['name']} ({drag['values'][2]:+.1f} pts). "
                            "Contributions are points of the index change, not growth in the component.",
                            f"{src}, Table {table}", "warn"))

    semi = next(r for r in rows if "semiconductor" in r["name"])
    if mei["semi_yoy"] is not None:
        out.append(card("Leading index", f"Semiconductor imports {mei['semi_yoy']:+.1f}% on the year",
                        f"Monthly contribution: {semi['values'][1]:+.1f} pts in {month_label(mei['months3'][1])}, "
                        f"{semi['values'][2]:+.1f} pts in {month_label(m)}. "
                        + ("They lift the annual figure but added nothing in the latest two months."
                           if semi["values"][1] == semi["values"][2] == 0 else ""),
                        src + ", summary and Table 1"))
    out.append(card("Leading index", f"{len(up)} of {len(rows)} components added, {len(down)} subtracted",
                    f"Diffusion index reads {cur['leading_diffusion']}%. The report does not state its comparison window, "
                    "so it can differ from this month-on-month count.",
                    src + ", Tables 1 and 4", "warn" if len(up) < len(down) else "info"))

    for key, name in (("leading", "Leading"), ("coincident", "Coincident"), ("lagging", "Lagging")):
        if cur[key] >= max(v[key] for k, v in s.items() if k <= m):
            out.append(card(f"{name} index", f"{name} index at a record high: {cur[key]}",
                            f"Highest monthly reading since {month_label(min(s))}.", src + ", Table 4", "good"))

    co = mei["contrib"]["coincident"]
    drags = [r for r in co["rows"] if r["values"][2] < 0]
    out.append(card("Coincident index",
                    f"Current activity {co['total'][2]:+.1f}% on the month, {cur['coincident_yoy']:+.1f}% on the year",
                    ("Drag: " + ", ".join(f"{r['name']} ({r['values'][2]:+.1f} pts)" for r in drags) + "."
                     if drags else "No component pulled it down."),
                    src + ", Table 2", "good" if co["total"][2] > 0 else "warn"))

    if mei["smoothed"]:
        above = mei["smoothed"] >= 100
        out.append(card("Outlook", f"Smoothed leading index {mei['smoothed']}: {'above' if above else 'below'} trend",
                        f"The leading index is designed to signal 4-6 months ahead of {month_label(m)}.",
                        src + ", summary", "good" if above else "bad"))
    return out


def quarter_label(ym):
    return f"Q{(int(ym[5:7]) - 1) // 3 + 1} {ym[:4]}"


# key, topic, name in the title, is a rise good news (None = neutral), source note
SERIES_CARDS = (
    ("gdp", "Real GDP growth", "Real GDP growth", True, "DOSM open data"),
    ("cpi", "Headline inflation", "Headline inflation", False, "DOSM open data"),
    ("ppi", "Producer prices (PPI)", "Producer price inflation", None, "DOSM open data"),
    ("unemployment", "Unemployment rate", "Unemployment rate", False, "DOSM open data"),
    ("ipi", "Industrial production", "Industrial production growth", True, "DOSM open data"),
    ("iowrt", "Wholesale & retail trade", "Wholesale and retail trade volume growth", True, "DOSM open data"),
    ("services", "Services revenue", "Services revenue growth", True, "OpenDOSM services statistics"),
    ("construction", "Construction work done", "Construction work done growth", True, "OpenDOSM construction statistics"),
)


def dosm_insights(d, trade_release):
    out = []
    quarterly = {i[0] for i in INDICATORS if i[4] == "Q"}
    for key, topic, name, up_is_good, source in SERIES_CARDS:
        (_, before), (m, now) = d[key][-2], d[key][-1]
        label, word = (quarter_label, "quarter") if key in quarterly else (month_label, "month")
        diff = round(now - before, 2)
        tone = "info" if diff == 0 or up_is_good is None else ("good" if (diff > 0) == up_is_good else "warn")
        verb = "unchanged at" if diff == 0 else ("up to" if diff > 0 else "down to")
        year_ago = dict(d[key]).get(prev_month(m, 12))
        detail = f"Previous {word} {before:.1f}%"
        detail += f", a year earlier {year_ago:.1f}%." if year_ago is not None else "."
        if key != "unemployment":
            detail += " Year-on-year change."
        out.append(card(topic, f"{name} {verb} {now:.1f}% in {label(m)}", detail, f"{source}, {label(m)}", tone))

    ex, im = dict(d["exports"]), dict(d["imports"])
    m = max(ex)
    base = prev_month(m, 12)
    if base in ex:
        detail = (f"Base {month_label(base)}: RM{ex[base]:.1f}b. Imports RM{im[m]:.1f}b vs RM{im[base]:.1f}b. "
                  f"Surplus RM{ex[m] - im[m]:.1f}b vs RM{ex[base] - im[base]:.1f}b. ")
        before = prev_month(m)
        detail += f"Month on month: {(ex[m] / ex[before] - 1) * 100:+.1f}% from RM{ex[before]:.1f}b"
        source = f"DOSM open data, {month_label(m)}"
        t = trade_release
        if t and t["sa_mom"] is not None:
            detail += f" ({t['sa_mom']:+.1f}% seasonally adjusted)"
        detail += "."
        if t:
            detail += (f" Electrical & electronic products: RM{t['ee']:.1f}b, {t['ee_share']:.1f}% of exports, "
                       f"vs RM{t['ee_base']:.1f}b a year earlier")
            if t["ee_of_rise"] is not None:
                detail += f"; {t['ee_of_rise']:.0f}% of the annual rise"
            detail += "."
            source += " and External Trade (Headline) bulletin"
        out.append(card("Trade", f"Exports RM{ex[m]:.1f}b, {(ex[m] / ex[base] - 1) * 100:+.1f}% on the year",
                        detail, source, "good" if ex[m] >= ex[base] else "bad"))
    return out


def peer_insights(p):
    out = []
    cpi = {k: dict(v) for k, v in p["cpi"].items()}
    common = min(max(v) for v in cpi.values())
    gaps = [p["names"][k] for k in cpi if common not in cpi[k]]
    ranked = sorted((k for k in cpi if common in cpi[k]), key=lambda k: cpi[k][common])
    out.append(card("Peers",
                    f"Malaysia inflation {cpi['MY'][common]:.1f}% ranks {ranked.index('MY') + 1} of {len(ranked)} (1 = lowest)",
                    "Lowest to highest: " + ", ".join(f"{p['names'][k]} {cpi[k][common]:.1f}%" for k in ranked) + "."
                    + (f" Left out, no {month_label(common)} figure: {', '.join(gaps)}." if gaps else ""),
                    f"BIS consumer prices, {month_label(common)}"))

    rm, rate = p["policy_rate"]["MY"][-1]
    if rm in cpi["MY"]:
        out.append(card("Peers", f"Real policy rate about {rate - cpi['MY'][rm]:+.1f}%",
                        f"Policy rate {rate:.2f}% less headline inflation {cpi['MY'][rm]:.1f}% (backward-looking).",
                        f"BIS, {month_label(rm)}"))

    year = max(p["gdp"]["MY"])
    have = {k: v[year] for k, v in p["gdp"].items() if year in v}
    order = sorted(have, key=have.get, reverse=True)
    out.append(card("Peers",
                    f"Malaysia {year} GDP growth {have['MY']:.1f}% ranks {order.index('MY') + 1} of {len(order)} (1 = fastest)",
                    "Annual actuals: " + ", ".join(f"{p['names'][k]} {have[k]:.1f}%" for k in order) + ".",
                    f"World Bank, {year}"))
    return out


def main():
    mei = read_mei()
    api_latest = max(r["date"][:7] for r in dosm("economic_indicators"))
    d = read_dosm()
    p = read_peers()
    trade_release = read_trade_release(*d["exports"][-1])
    old_file = ROOT / "dist" / "insight-data.js"
    try:
        prices = read_prices()
        prices["vs_cpi"] = shop_vs_cpi(prices, d["cpi_food_index"])
    except Exception as e:  # a third-party source: keep the last good figures rather than fail the whole build
        print(f"WARNING: ManaMurah prices not updated ({e!r})")
        prices = None
        if old_file.exists():
            prices = json.loads(old_file.read_text(encoding="utf-8").strip()[len("window.DATA="):-1]).get("prices")
    data = {
        "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "mei": mei, "api_composite_latest": api_latest, "dosm": d, "peers": p,
        "indicators": [dict(zip(("id", "sector", "label", "type", "freq", "mode"), i)) for i in INDICATORS],
        "prices": prices,
        "insights": mei_insights(mei) + dosm_insights(d, trade_release) + (prices_insights(prices) if prices else []) + peer_insights(p),
    }
    (ROOT / "dist").mkdir(exist_ok=True)
    out = ROOT / "dist" / "insight-data.js"
    if out.exists():  # keep the old build time if no figure changed, so nothing is committed
        old = json.loads(out.read_text(encoding="utf-8").strip()[len("window.DATA="):-1])
        if {**old, "built": None} == {**json.loads(json.dumps(data)), "built": None}:
            data["built"] = old["built"]
    out.write_bytes(
        ("window.DATA=" + json.dumps(data, separators=(",", ":")) + ";\n").encode("utf-8"))
    shutil.copyfile(ROOT / "app" / "insight.html", ROOT / "dist" / "insight.html")
    print(f"MEI {mei['month']} | API composite {api_latest} | {len(mei['series'])} months | "
          f"{len(data['insights'])} insights")
    for c in data["insights"]:
        print(f"- [{c['topic']}] {c['title']}")


if __name__ == "__main__":
    main()
