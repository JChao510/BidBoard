#!/usr/bin/env python3
"""
SAM.gov daily opportunity tracker.

Pulls every opportunity posted on SAM.gov for a given day (default: yesterday),
drops award notices / justifications / surplus sales, applies the value floor
and any optional filters from config.json, then writes an HTML + CSV digest and
optionally emails it or pings a Discord webhook.

Stdlib only. Needs env var SAM_API_KEY (free key: sam.gov > Account Details).
"""
import argparse
import csv
import datetime as dt
import html
import json
import os
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

API_URL = "https://api.sam.gov/opportunities/v2/search"
PAGE = 1000  # API max
HERE = Path(__file__).resolve().parent

DEFAULT_CONFIG = {
    "min_value": 5000,
    # Notice types to keep. Award Notice / Justification / Sale of Surplus Property
    # are left out because you can't bid on them.
    "keep_types": [
        "Solicitation",
        "Combined Synopsis/Solicitation",
        "Presolicitation",
        "Sources Sought",
        "Special Notice",
    ],
    "naics_prefixes": [],   # e.g. ["3339", "541330"]; empty = all
    "keywords": [],         # match title, any of them; empty = all
    "exclude_keywords": [], # drop if title contains any
    "states": [],           # place-of-performance state codes, e.g. ["AZ"]; empty = all
    "set_asides": [],       # e.g. ["SBA", "SBP"]; empty = all (incl. none)
    # Listings whose title matches any of these get starred under "Your picks".
    # They are NOT filtered out of anything else.
    "pick_keywords": [],
    "pick_naics_prefixes": [],
    "site_days": 14,        # how many days of listings the web page keeps
    "site_url": "",         # your GitHub Pages URL, used in email/Discord links
    "brand_name": "Bidboard",
    "tagline": "Every new federal contract, sorted by the work you do.",
    "output_dir": "digests",
}

# NAICS prefix -> plain-English job category. Longest matching prefix wins.
CATEGORIES = {
    "11": "Agriculture & Forestry", "21": "Mining & Oil/Gas", "22": "Utilities & Energy",
    "23": "Construction", "236": "Construction: Buildings", "237": "Construction: Heavy & Civil",
    "238": "Construction: Specialty Trades (HVAC, Electrical, Plumbing)",
    "31": "Manufacturing: Food, Textiles & Apparel", "32": "Manufacturing: Chemicals, Plastics & Materials",
    "33": "Manufacturing: Other", "331": "Manufacturing: Metals",
    "332": "Manufacturing: Fabricated Metal & Machining", "333": "Manufacturing: Machinery & Equipment",
    "334": "Electronics, Computers & Instruments", "335": "Electrical Equipment & Components",
    "336": "Vehicles, Aircraft & Ship Parts", "339": "Medical Devices & Misc. Products",
    "42": "Supplies & Wholesale Products", "44": "Retail Products", "45": "Retail Products",
    "48": "Transportation & Logistics", "49": "Transportation & Logistics",
    "51": "Telecom, Media & Data", "52": "Finance & Insurance", "53": "Real Estate & Equipment Rental",
    "54": "Professional Services (Other)", "5411": "Legal Services", "5412": "Accounting",
    "5413": "Engineering & Architecture", "5414": "Design Services", "5415": "IT & Software",
    "5416": "Consulting & Management", "5417": "Research & Development",
    "5418": "Marketing & Advertising", "5419": "Professional Services (Other)",
    "55": "Management", "56": "Admin & Support Services", "5616": "Security Services",
    "5617": "Facilities, Janitorial & Grounds", "562": "Waste & Environmental Remediation",
    "61": "Training & Education", "62": "Healthcare & Social Services", "71": "Recreation",
    "72": "Lodging & Food Services", "81": "Other Services", "811": "Repair & Maintenance",
    "92": "Government & Public Admin",
}


_GEO = None


def geo_index():
    """zip -> (lat, lon) and (CITY, ST) -> (lat, lon), from the bundled zipcodes package."""
    global _GEO
    if _GEO is None:
        try:
            import zipcodes
            zips, cities = {}, {}
            for z in zipcodes.list_all():
                try:
                    ll = (round(float(z["lat"]), 3), round(float(z["long"]), 3))
                except (TypeError, ValueError):
                    continue
                zips[z["zip_code"]] = ll
                cities.setdefault((z["city"].upper(), z["state"]), ll)
            _GEO = (zips, cities)
        except ImportError:
            print("zipcodes not installed; distance search disabled (pip install zipcodes)")
            _GEO = ({}, {})
    return _GEO


def locate(r):
    pop = r.get("placeOfPerformance") or {}
    zips, cities = geo_index()
    z = str(pop.get("zip") or "")[:5]
    if z in zips:
        return zips[z]
    city = pop.get("city") or {}
    name = (city.get("name") if isinstance(city, dict) else "") or ""
    return cities.get((name.upper(), state_of(r)))


def categorize(naics):
    naics = str(naics or "")
    for n in range(len(naics), 1, -1):
        if naics[:n] in CATEGORIES:
            return CATEGORIES[naics[:n]]
    return "Uncategorized"


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if path and Path(path).exists():
        cfg.update(json.loads(Path(path).read_text()))
    return cfg


def fetch_page(api_key, day, offset):
    params = {
        "api_key": api_key,
        "postedFrom": day.strftime("%m/%d/%Y"),
        "postedTo": day.strftime("%m/%d/%Y"),
        "limit": PAGE,
        "offset": offset,
    }
    url = API_URL + "?" + urllib.parse.urlencode(params)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code == 429:
                sys.exit("SAM.gov says you've hit your daily API request limit (429). "
                         "Try again tomorrow, or get a SAM.gov role for a higher quota.")
            if e.code in (401, 403):
                sys.exit(f"SAM.gov rejected the API key ({e.code}): {body}")
            if attempt == 2:
                sys.exit(f"SAM.gov error {e.code}: {body}")
        except urllib.error.URLError as e:
            if attempt == 2:
                sys.exit(f"Network error reaching SAM.gov: {e}")
        time.sleep(5 * (attempt + 1))


def fetch_day(api_key, day):
    """Fetch every notice posted on `day`, handling both offset styles the API
    has been documented with (record offset vs page index)."""
    first = fetch_page(api_key, day, 0)
    total = int(first.get("totalRecords") or 0)
    rows = {r["noticeId"]: r for r in first.get("opportunitiesData") or []}
    page_no = 1
    while len(rows) < total:
        before = len(rows)
        data = fetch_page(api_key, day, page_no * PAGE)  # record-offset style
        got = data.get("opportunitiesData") or []
        if not got:
            data = fetch_page(api_key, day, page_no)  # page-index style
            got = data.get("opportunitiesData") or []
        for r in got:
            rows[r["noticeId"]] = r
        if len(rows) == before:
            break
        page_no += 1
    return list(rows.values()), total


def award_amount(r):
    a = r.get("award") or {}
    amt = a.get("amount") if isinstance(a, dict) else None
    try:
        return float(str(amt).replace(",", "").replace("$", "")) if amt not in (None, "") else None
    except ValueError:
        return None


def state_of(r):
    pop = r.get("placeOfPerformance") or {}
    st = pop.get("state") or {}
    return (st.get("code") or "").upper() if isinstance(st, dict) else ""


def passes(r, cfg):
    if r.get("type") not in cfg["keep_types"]:
        return False
    amt = award_amount(r)
    if amt is not None and amt < cfg["min_value"]:
        return False
    title = (r.get("title") or "").lower()
    if cfg["keywords"] and not any(k.lower() in title for k in cfg["keywords"]):
        return False
    if any(k.lower() in title for k in cfg["exclude_keywords"]):
        return False
    naics = str(r.get("naicsCode") or "")
    if cfg["naics_prefixes"] and not any(naics.startswith(p) for p in cfg["naics_prefixes"]):
        return False
    if cfg["states"] and state_of(r) not in [s.upper() for s in cfg["states"]]:
        return False
    if cfg["set_asides"] and (r.get("typeOfSetAside") or "") not in cfg["set_asides"]:
        return False
    return True


def is_pick(r, cfg):
    title = (r.get("title") or "").lower()
    naics = str(r.get("naicsCode") or "")
    return (any(k.lower() in title for k in cfg["pick_keywords"])
            or any(naics.startswith(p) for p in cfg["pick_naics_prefixes"]))


def simplify(r):
    poc = (r.get("pointOfContact") or [{}])[0] or {}
    pop = r.get("placeOfPerformance") or {}
    city = (pop.get("city") or {}).get("name", "") if isinstance(pop.get("city"), dict) else ""
    amt = award_amount(r)
    return {
        "title": r.get("title") or "(untitled)",
        "type": r.get("type") or "",
        "agency": r.get("fullParentPathName") or r.get("department") or "",
        "solicitation": r.get("solicitationNumber") or "",
        "posted": r.get("postedDate") or "",
        "deadline": (r.get("responseDeadLine") or "")[:16].replace("T", " "),
        "naics": r.get("naicsCode") or "",
        "category": categorize(r.get("naicsCode")),
        "state": state_of(r),
        "geo": locate(r),
        "set_aside": r.get("typeOfSetAsideDescription") or "None",
        "place": ", ".join(x for x in [city, state_of(r)] if x),
        "value": f"${amt:,.0f}" if amt is not None else "Not listed",
        "contact": poc.get("email") or poc.get("fullName") or "",
        "link": f"https://sam.gov/opp/{r['noticeId']}/view",
    }


def render_html(items, day, total_raw, cfg):
    by_type = {}
    for it in items:
        by_type.setdefault(it["type"], []).append(it)
    e = html.escape
    sections = []
    for t in cfg["keep_types"]:
        group = sorted(by_type.get(t, []), key=lambda x: x["deadline"] or "9999")
        if not group:
            continue
        cards = "".join(f"""
        <div class="card">
          <a class="title" href="{e(i['link'])}" target="_blank">{e(i['title'])}</a>
          <div class="agency">{e(i['agency'])}</div>
          <div class="meta">
            <span><b>Due</b> {e(i['deadline'] or 'n/a')}</span>
            <span><b>Value</b> {e(i['value'])}</span>
            <span><b>NAICS</b> {e(i['naics'])}</span>
            <span><b>Set-aside</b> {e(i['set_aside'])}</span>
            <span><b>Where</b> {e(i['place'] or 'n/a')}</span>
            <span><b>Sol #</b> {e(i['solicitation'])}</span>
            <span><b>Contact</b> {e(i['contact'])}</span>
          </div>
        </div>""" for i in group)
        sections.append(f"<h2>{e(t)} <small>({len(group)})</small></h2>{cards}")
    body = "".join(sections) or "<p>Nothing matched your filters today.</p>"
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SAM.gov digest {day}</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#1c1c1c;background:#fafaf8}}
 h1{{margin-bottom:4px}} .sub{{color:#666;margin-bottom:24px}}
 h2{{border-bottom:2px solid #ddd;padding-bottom:4px;margin-top:32px}} h2 small{{color:#888;font-weight:normal}}
 .card{{background:#fff;border:1px solid #e3e3e0;border-radius:8px;padding:12px 14px;margin:10px 0}}
 .title{{font-weight:600;font-size:16px;color:#0b4f8a;text-decoration:none}} .title:hover{{text-decoration:underline}}
 .agency{{color:#555;font-size:13px;margin:2px 0 8px}}
 .meta{{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;color:#333}} .meta b{{color:#777;font-weight:500}}
</style></head><body>
<h1>SAM.gov opportunities posted {day}</h1>
<div class="sub">{len(items)} biddable matches out of {total_raw} total notices · floor ${cfg['min_value']:,}</div>
{body}
</body></html>"""


def write_csv(items, path):
    if not items:
        path.write_text("")
        return
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(items[0].keys()))
        w.writeheader()
        w.writerows(items)


def build_site(cfg, today_stamp, latest_day=None, latest_total=0):
    """Merge the last N days of saved listings into docs/index.html."""
    data_dir, docs = HERE / "data", HERE / "docs"
    docs.mkdir(exist_ok=True)
    files = sorted(data_dir.glob("????-??-??.json"))
    for old in files[:-cfg["site_days"]]:
        old.unlink()
    merged, seen = [], set()
    for f in sorted(data_dir.glob("????-??-??.json"), reverse=True):
        for it in json.loads(f.read_text()):
            key = it["link"]
            if key not in seen:
                seen.add(key)
                merged.append(it)
    payload = {
        "generated": today_stamp,
        "has_picks": bool(cfg["pick_keywords"] or cfg["pick_naics_prefixes"]),
        "brand": cfg.get("brand_name", ""),
        "tagline": cfg.get("tagline", ""),
        "site_days": cfg["site_days"],
        "latest_day": latest_day,
        "latest_total": latest_total,
        "items": merged,
    }
    blob = json.dumps(payload).replace("</", "<\\/")
    template = (HERE / "site_template.html").read_text()
    page = template.replace('/*__DATA__*/{"generated":"","items":[]}', blob)
    (docs / "index.html").write_text(page)
    (docs / ".nojekyll").write_text("")
    return len(merged)


def send_email(html_body, csv_path, day, count):
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    user, pwd, to = os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"), os.getenv("EMAIL_TO")
    if not (user and pwd and to):
        return False
    msg = EmailMessage()
    msg["Subject"] = f"SAM.gov: {count} new opportunities ({day})"
    msg["From"], msg["To"] = user, to
    site = os.getenv("SITE_URL", "")
    msg.set_content(f"{count} new opportunities. Browse them: {site}" if site
                    else f"{count} new opportunities. Open the HTML version or the attached CSV.")
    msg.add_alternative(html_body, subtype="html")
    if csv_path.stat().st_size:
        msg.add_attachment(csv_path.read_bytes(), maintype="text", subtype="csv",
                           filename=csv_path.name)
    with smtplib.SMTP_SSL(host, int(os.getenv("SMTP_PORT", "465"))) as s:
        s.login(user, pwd)
        s.send_message(msg)
    return True


def send_discord(items, day):
    hook = os.getenv("DISCORD_WEBHOOK")
    if not hook:
        return False
    lines = [f"**SAM.gov: {len(items)} new opportunities ({day})**"]
    for i in sorted(items, key=lambda x: x["deadline"] or "9999")[:15]:
        lines.append(f"• [{i['title'][:90]}]({i['link']}) | due {i['deadline'] or 'n/a'}")
    if len(items) > 15:
        lines.append(f"...and {len(items) - 15} more in the full digest.")
    if os.getenv("SITE_URL"):
        lines.append(f"Browse all: {os.getenv('SITE_URL')}")
    content = "\n".join(lines)[:1990]
    req = urllib.request.Request(hook, data=json.dumps({"content": content}).encode(),
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "sam-bot"})
    urllib.request.urlopen(req, timeout=30)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="MM/DD/YYYY, default yesterday")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--from-file", help="use a saved API JSON response instead of calling SAM.gov")
    args = ap.parse_args()

    cfg = load_config(args.config)
    day = (dt.datetime.strptime(args.date, "%m/%d/%Y").date() if args.date
           else dt.date.today() - dt.timedelta(days=1))

    if args.from_file:
        data = json.loads(Path(args.from_file).read_text())
        raw, total = data.get("opportunitiesData") or [], int(data.get("totalRecords") or 0)
    else:
        key = os.getenv("SAM_API_KEY")
        if not key:
            sys.exit("Set SAM_API_KEY first (sam.gov > Account Details > Public API Key).")
        raw, total = fetch_day(key, day)

    stamp = day.isoformat()
    items = []
    for r in raw:
        if passes(r, cfg):
            it = simplify(r)
            it["pick"] = is_pick(r, cfg)
            it["day"] = stamp
            items.append(it)
    out = HERE / cfg["output_dir"]
    out.mkdir(exist_ok=True)
    (HERE / "data").mkdir(exist_ok=True)
    (HERE / "data" / f"{stamp}.json").write_text(json.dumps(items))
    site_total = build_site(cfg, dt.date.today().isoformat(), stamp, total)
    print(f"Site rebuilt: {site_total} listings across the last {cfg['site_days']} days -> docs/index.html")
    html_body = render_html(items, stamp, total, cfg)
    html_path, csv_path = out / f"{stamp}.html", out / f"{stamp}.csv"
    html_path.write_text(html_body)
    (out / "latest.html").write_text(html_body)
    write_csv(items, csv_path)

    print(f"{stamp}: {total} notices posted, {len(items)} kept -> {html_path}")
    if cfg.get("site_url"):
        os.environ.setdefault("SITE_URL", cfg["site_url"])
    if send_email(html_body, csv_path, stamp, len(items)):
        print("Emailed digest.")
    if send_discord(items, stamp):
        print("Posted to Discord.")


if __name__ == "__main__":
    main()
