#!/usr/bin/env python3
"""
Doomsday Watch
--------------
Opens the SM Cinema movie page in a headless browser, walks through every date
in the date strip, reads the showtimes for ONE cinema, keeps only the
Director's Club ones, and sends a phone push (via ntfy.sh) when something
changes:

  * a new date shows up in the strip (new schedule released)
  * a new Director's Club showtime appears on any date
  * a Director's Club showtime that was SOLD OUT has seats again

It also tells you when it could not read the page, and a manual run from the
GitHub Actions tab always sends you a status message (handy as a test).

Config (environment variables)
  MOVIE_URL    required  the Avengers: Doomsday page on the SM Cinema site
  NTFY_TOPIC   required  your private ntfy topic (just the name, not a link)
  CINEMA       optional  default "SM CDO Downtown Premier"
  FORMAT_TAG   optional  default "DIRECTORS CLUB"  (matched ignoring spaces/punctuation)
  STATE_FILE   optional  default "state.json"
  WATCH_EVERY  optional  seconds; if set, loops forever (for running on your own PC)
"""
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

MOVIE_URL = os.environ.get("MOVIE_URL", "").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip().rstrip("/").split("/")[-1]  # tolerates a pasted link
CINEMA = os.environ.get("CINEMA", "SM CDO Downtown Premier")
FORMAT_TAG = re.sub(r"[^A-Z]", "", os.environ.get("FORMAT_TAG", "DIRECTORS CLUB").upper())
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
WATCH_EVERY = int(os.environ.get("WATCH_EVERY", "0") or 0)
MANUAL = os.environ.get("GITHUB_EVENT_NAME", "") == "workflow_dispatch"  # "Run workflow" button

TIME_RE = re.compile(r"^(\d{1,2}:\d{2})\s*(AM|PM)\b(.*)$", re.I)

# Finds the date tabs (text like "WED 16 DEC"), returns their labels, and marks
# the one equal to `target` with data-dw="1" so Playwright can find it.
JS_TABS = r"""
(target) => {
  const re = /^(MON|TUE|WED|THU|FRI|SAT|SUN)\s+\d{1,2}\s+(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)$/i;
  const norm = e => (e.innerText || '').trim().replace(/\s+/g, ' ');
  const hits = [...document.querySelectorAll('body *')].filter(e => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && re.test(norm(e)) &&
           ![...e.children].some(c => re.test(norm(c)));
  });
  document.querySelectorAll('[data-dw]').forEach(e => e.removeAttribute('data-dw'));
  const labels = hits.map(e => norm(e).toUpperCase());
  if (target) { const i = labels.indexOf(target); if (i >= 0) hits[i].setAttribute('data-dw', '1'); }
  return labels;
}
"""

# For the debug files: what the date tab looks like and what is sitting on top of it.
JS_DEBUG = r"""
() => {
  const tab = document.querySelector('[data-dw]') || document.querySelector('[class*="date-picker"]');
  if (!tab) return 'no date tab found';
  const r = tab.getBoundingClientRect();
  const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  let strip = tab;
  for (let i = 0; i < 6 && strip.parentElement; i++) strip = strip.parentElement;
  return ['TAB: ' + tab.outerHTML.slice(0, 400),
          'TOPMOST ELEMENT AT TAB CENTER: ' + (top ? top.outerHTML.slice(0, 400) : 'none'),
          'DATE STRIP HTML:\n' + strip.outerHTML.slice(0, 30000)].join('\n\n');
}
"""


class ScheduleError(Exception):
    pass


# --------------------------------------------------------------------------
# Parsing (pure functions, easy to test)
# --------------------------------------------------------------------------
def parse_cinema_section(text, cinema):
    """Return the Director's Club showtimes listed under `cinema`, or None if
    the cinema heading isn't on the page."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    want = cinema.lower()
    start = next((i for i, l in enumerate(lines) if want in l.lower()), None)
    if start is None:
        return None

    shows, cur = [], None
    for line in lines[start + 1:]:
        low = line.lower()
        # end of this cinema's block: "Add cinemas" button or another SM branch heading
        if low in ("add cinemas", "add cinema") or (low.startswith("sm ") and want not in low):
            break
        m = TIME_RE.match(line)
        if m:
            cur = {"time": f"{m.group(1)} {m.group(2).upper()}", "attrs": m.group(3).upper()}
            shows.append(cur)
        elif cur is not None and not low.startswith("all showtimes"):
            cur["attrs"] += " " + line.upper()

    result = []
    for s in shows:
        squashed = re.sub(r"[^A-Z]", "", s["attrs"])
        if FORMAT_TAG in squashed:
            result.append({"time": s["time"], "sold_out": "SOLDOUT" in squashed})
    return result


def diff(old, new):
    """Compare two {date_label: [shows]} snapshots. Returns (lines, has_format_news)."""
    lines, important = [], False
    for date, shows in new.items():
        if date not in old:
            if shows:
                lines.append(f"{date.title()}: NEW DATE, Director's Club at " + ", ".join(s["time"] for s in shows))
                important = True
            else:
                lines.append(f"{date.title()}: new date open (no Director's Club yet)")
            continue
        before = {s["time"]: s for s in old[date]}
        for s in shows:
            o = before.get(s["time"])
            if o is None:
                lines.append(f"{date.title()}: NEW Director's Club {s['time']}" + (" (sold out)" if s["sold_out"] else ""))
                important = True
            elif o["sold_out"] and not s["sold_out"]:
                lines.append(f"{date.title()}: {s['time']} Director's Club has seats again")
                important = True
    return lines, important


def summary(snapshot):
    out = []
    for date, shows in snapshot.items():
        if shows:
            out.append(f"{date.title()}: " + ", ".join(s["time"] + (" (sold out)" if s["sold_out"] else "") for s in shows))
    return "\n".join(out) or "No Director's Club showtimes yet."


# --------------------------------------------------------------------------
# Browser
# --------------------------------------------------------------------------
def accept_cookies(page):
    for loc in (page.get_by_role("button", name=re.compile(r"^accept$", re.I)),
                page.get_by_text(re.compile(r"^\s*accept\s*$", re.I))):
        try:
            if loc.count():
                loc.first.click(timeout=3000)
                page.wait_for_timeout(500)
                return
        except Exception:
            pass


def ensure_cinema(page):
    """A fresh browser has no saved cinema, so pick it through 'Add cinemas'."""
    if page.get_by_text(CINEMA, exact=False).count():
        return
    try:
        page.get_by_text(re.compile(r"^\s*add cinemas?\s*$", re.I)).first.click(timeout=5000)
        page.wait_for_timeout(1000)
        box = page.locator("input[type=search], input[type=text]")
        if box.count():
            box.first.fill(CINEMA)
            page.wait_for_timeout(800)
        page.get_by_text(CINEMA, exact=False).first.click(timeout=5000)
        for name in ("done", "apply", "save", "confirm", "ok"):
            b = page.get_by_role("button", name=re.compile(rf"^{name}$", re.I))
            if b.count():
                b.first.click(timeout=3000)
                break
        page.wait_for_timeout(1500)
    except Exception as e:
        print("cinema selection step failed:", e)


def click_date(page, label, force_js):
    """Select a date tab. Tries a normal click first; if something is covering
    the tab, sends the click through the page's own code instead.
    Returns True if the fallback had to be used."""
    page.evaluate(JS_TABS, label)  # tags this tab with data-dw="1"
    tab = page.locator('[data-dw="1"]').first
    if not force_js:
        try:
            tab.evaluate("e => e.scrollIntoView({block: 'center', inline: 'center'})", timeout=3000)
            tab.click(timeout=3000)
            return False
        except Exception:
            pass
    tab.dispatch_event("click", timeout=3000)
    return True


NEXT_SELECTORS = (
    '[aria-label*="next" i]',
    '[class*="date-picker"][class*="next" i]',
    '[class*="date-picker"] [class*="next" i]',
    'button:has-text("›")',
    'text="›"',
)


def click_next(page):
    for sel in NEXT_SELECTORS:
        loc = page.locator(sel)
        if not loc.count():
            continue
        try:
            loc.first.click(timeout=2000)
            return True
        except Exception:
            try:
                loc.first.dispatch_event("click", timeout=2000)
                return True
            except Exception:
                continue
    return False


def save_debug(page):
    try:
        Path("debug").mkdir(exist_ok=True)
        page.screenshot(path="debug/page.png", full_page=True)
        Path("debug/page.txt").write_text(page.inner_text("body"), encoding="utf-8")
        Path("debug/dom.txt").write_text(str(page.evaluate(JS_DEBUG)), encoding="utf-8")
    except Exception as e:
        print("could not save debug files:", e)


def fetch_schedule():
    from playwright.sync_api import sync_playwright

    snapshot = {}
    paged = False      # did the next-arrow reveal more dates at least once?
    force_js = False   # switch to script clicks once a normal click gets blocked
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            viewport={"width": 1400, "height": 1000},
            locale="en-PH",
            timezone_id="Asia/Manila",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        )
        page = ctx.new_page()
        try:
            page.goto(MOVIE_URL, wait_until="networkidle", timeout=60000)
            accept_cookies(page)
            ensure_cinema(page)

            for _ in range(40):  # safety cap on how many times we page the date strip
                fresh = [l for l in page.evaluate(JS_TABS, None) if l not in snapshot]
                if not snapshot and not fresh:
                    raise ScheduleError("no date tabs found on the page")
                for label in fresh:
                    force_js = click_date(page, label, force_js) or force_js
                    try:
                        page.wait_for_load_state("networkidle", timeout=4000)
                    except Exception:
                        pass
                    page.wait_for_timeout(700)
                    shows = parse_cinema_section(page.inner_text("body"), CINEMA)
                    if shows is None:
                        raise ScheduleError(f"cinema '{CINEMA}' not found on {label}")
                    snapshot[label] = shows
                if not click_next(page):
                    break
                page.wait_for_timeout(700)
                if not [l for l in page.evaluate(JS_TABS, None) if l not in snapshot]:
                    break
                paged = True
            if not paged and os.environ.get("GITHUB_EVENT_NAME", "") != "schedule":
                save_debug(page)  # so we can see why the arrow found nothing new
        except Exception:
            save_debug(page)
            raise
        finally:
            browser.close()
    return snapshot, paged


# --------------------------------------------------------------------------
# Notify + state
# --------------------------------------------------------------------------
def notify(title, message, priority="default"):
    print(f"[notify] {title}\n{message}\n")
    if not NTFY_TOPIC:
        return
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Tags": "tickets", "Click": MOVIE_URL},
    )
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print("ntfy failed:", e)


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"dates": None, "fail_streak": 0}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def short_err(e):
    lines = [l for l in str(e).strip().splitlines() if l.strip()]
    return (lines[0] if lines else type(e).__name__)[:200]


def run_once():
    """Returns True if the page was read, False if it could not be."""
    state = load_state()
    first_attempt = state.get("dates") is None and state.get("fail_streak", 0) == 0
    try:
        current, paged = fetch_schedule()
    except Exception as e:
        state["fail_streak"] = state.get("fail_streak", 0) + 1
        print("fetch failed:", e)
        # tell you right away on a manual run or the very first try; otherwise once, after 3 misses
        if MANUAL or first_attempt or state["fail_streak"] == 3:
            notify("Doomsday Watch can't read the page",
                   f"{short_err(e)}\nOpen the run on GitHub (Actions tab) and download the debug files.")
        save_state(state)
        return False

    state["fail_streak"] = 0
    dates = list(current)
    coverage = f"Checked {len(dates)} dates: {dates[0].title()} to {dates[-1].title()}."
    if not paged:
        coverage += (" No later dates appeared after clicking the next arrow; if the site"
                     " has more, the watcher cannot see them yet.")
    print(coverage)

    if state.get("dates") is None:
        notify("Doomsday Watch is running", f"{CINEMA}\n{coverage}\n" + summary(current), "low")
    else:
        lines, important = diff(state["dates"], current)
        if lines:
            notify("Director's Club update" if important else "New dates open",
                   "\n".join(lines), "high" if important else "default")
        else:
            print("no changes")
            if MANUAL:
                notify("Doomsday Watch: no changes", f"{coverage}\n" + summary(current), "low")
    state["dates"] = current
    save_state(state)
    return True


def main():
    if not MOVIE_URL:
        sys.exit("Set MOVIE_URL to the SM Cinema page for Avengers: Doomsday.")
    if WATCH_EVERY:
        while True:
            run_once()
            time.sleep(WATCH_EVERY)
    else:
        ok = run_once()
        sys.exit(0 if (ok or not MANUAL) else 1)  # red tick on a failed manual run


if __name__ == "__main__":
    main()
