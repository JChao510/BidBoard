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
    "output_dir": "digests",
}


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


def send_email(html_body, csv_path, day, count):
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    user, pwd, to = os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"), os.getenv("EMAIL_TO")
    if not (user and pwd and to):
        return False
    msg = EmailMessage()
    msg["Subject"] = f"SAM.gov: {count} new opportunities ({day})"
    msg["From"], msg["To"] = user, to
    msg.set_content(f"{count} new opportunities. Open the HTML version or the attached CSV.")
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

    items = [simplify(r) for r in raw if passes(r, cfg)]
    out = HERE / cfg["output_dir"]
    out.mkdir(exist_ok=True)
    stamp = day.isoformat()
    html_body = render_html(items, stamp, total, cfg)
    html_path, csv_path = out / f"{stamp}.html", out / f"{stamp}.csv"
    html_path.write_text(html_body)
    (out / "latest.html").write_text(html_body)
    write_csv(items, csv_path)

    print(f"{stamp}: {total} notices posted, {len(items)} kept -> {html_path}")
    if send_email(html_body, csv_path, stamp, len(items)):
        print("Emailed digest.")
    if send_discord(items, stamp):
        print("Posted to Discord.")


if __name__ == "__main__":
    main()
