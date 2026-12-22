"""YC company directory scraper, run from the terminal.

    py scraper.py                    paste links one at a time
    py scraper.py "LINK" [options]   scrape straight away
    py scraper.py --help             list the options

It opens the link in a test browser, scrolls to the bottom the way a person
would, then opens each company page to read its team size, and saves it all
(text only) to a CSV file.
"""

import argparse
import csv
import os
import random
import re
import shlex
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit("Playwright is not installed. Run:  py -m pip install -r requirements.txt")

OUTPUT_DIR = Path(__file__).resolve().parent / "output"
EXAMPLE_LINK = "https://www.ycombinator.com/companies?batch=Summer%202026"

# Per speed: scroll distance (share of the window height) and pause (milliseconds).
SPEEDS = {
    "slow": ((0.25, 0.5), (500, 1100)),
    "normal": ((0.4, 0.8), (250, 650)),
    "fast": ((0.7, 1.1), (100, 250)),
}

# Pause between company pages, per speed (milliseconds).
COMPANY_PAUSE = {"slow": (1500, 3000), "normal": (500, 1200), "fast": (200, 500)}
MAX_FAILURES_IN_A_ROW = 5

# When to give up if the page stops delivering new companies.
MAX_EMPTY_TRIES = 6
MAX_SECONDS_WITHOUT_NEW = 45

# Exit codes, in case you call the scraper from another script.
OK, FAILED, INCOMPLETE = 0, 1, 2

# Reads the text of every company card on the page. Logos are ignored.
READ_CARDS_JS = """
() => [...document.querySelectorAll('a[class*="_company_"][href^="/companies/"]')].map(card => {
  const text = el => el ? el.textContent.trim() : '';
  const name = card.querySelector('[class*="_coName_"]');
  const pills = card.querySelector('[class*="_pillWrapper_"]');
  const below = name ? name.parentElement.nextElementSibling : null;
  const links = pills ? [...pills.querySelectorAll('a')] : [];
  const isBatch = a => (a.getAttribute('href') || '').includes('batch=');
  return {
    id: card.getAttribute('href'),
    name: text(name),
    location: text(card.querySelector('[class*="_coLocation_"]')),
    description: below && below !== pills ? text(below) : '',
    batch: text(links.find(isBatch)),
    tags: links.filter(a => !isBatch(a)).map(text).filter(Boolean),
  };
})
"""


# Reads the number next to "Team Size:" on a company page. Empty if not listed.
TEAM_SIZE_JS = """
() => {
  const label = [...document.querySelectorAll('span')].find(s => s.textContent.trim() === 'Team Size:');
  return label && label.nextElementSibling ? label.nextElementSibling.textContent.trim() : '';
}
"""


class ScrapeError(Exception):
    pass


class StopOnCtrlC:
    """While a page is being scraped, Ctrl+C means 'stop and save'."""

    def __enter__(self):
        self.requested = False
        self._pressed_at = 0.0
        self._previous = signal.signal(signal.SIGINT, self._handle)
        return self

    def __exit__(self, *_):
        signal.signal(signal.SIGINT, self._previous)

    def _handle(self, *_):
        if not self.requested:
            self.requested = True
            self._pressed_at = time.monotonic()
        elif time.monotonic() - self._pressed_at > 3:
            os._exit(130)  # pressed again because it is stuck: quit at once


def normalize_link(link):
    """Return a clean directory link, or None if it is not a YC directory link."""
    link = link.strip().strip("\"'<>").strip()
    if link and "://" not in link:
        link = "https://" + link
    parts = urlsplit(link)
    if parts.hostname not in ("ycombinator.com", "www.ycombinator.com"):
        return None
    if parts.path.rstrip("/") != "/companies":
        return None
    return link


def read_total(page):
    """Read 'Showing 40 of 1,000+ companies' -> (1000, True). None if not shown."""
    body = page.inner_text("body")
    if "no matching companies found" in body.lower():
        return 0, False
    match = re.search(r"Showing\s+[\d,]+\s+of\s+([\d,]+)(\+?)\s+compan", body)
    if not match:
        return None
    return int(match.group(1).replace(",", "")), match.group(2) == "+"


def open_directory(page, link, stop):
    """Load the link and wait until the list has settled. None if stopped."""
    page.goto(link, wait_until="domcontentloaded", timeout=60_000)

    previous, steady = None, 0
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if stop.requested:
            return None
        page.wait_for_timeout(500)
        total = read_total(page)
        first_ids = [card["id"] for card in page.evaluate(READ_CARDS_JS)[:40]]
        state = (total, first_ids)
        ready = total is not None and (first_ids or total[0] == 0)
        steady = steady + 1 if ready and state == previous else 0
        # Wait longer before believing there are no results at all.
        if steady >= (10 if total and total[0] == 0 else 3):
            return total
        previous = state

    raise ScrapeError(
        "The company list did not appear. Check your internet and try again. "
        "If the page looks normal in the browser, YC may have changed its layout."
    )


def human_scroll(page, speed):
    """One scroll movement with an uneven distance and pause."""
    distance, pause = SPEEDS[speed]
    height = page.evaluate("() => window.innerHeight")
    page.mouse.wheel(0, int(height * random.uniform(*distance)))
    page.wait_for_timeout(random.randint(*pause))

    if speed != "fast" and random.random() < 0.07:  # stop a moment, as if reading
        page.wait_for_timeout(random.randint(600, 1400))
    if speed != "fast" and random.random() < 0.05:  # drift back up a little
        page.mouse.wheel(0, -random.randint(80, 200))
        page.wait_for_timeout(random.randint(200, 500))


def at_bottom(page):
    return page.evaluate(
        "() => window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4"
    )


def scroll_and_collect(page, found, total, more_than, options, stop):
    """Scroll and fill `found` until there is nothing left to load, or we should stop."""
    width, height = page.evaluate("() => [window.innerWidth, window.innerHeight]")
    page.mouse.move(width * 0.6, height * 0.5)  # keep the mouse over the list

    shown_total = f"{total:,}{'+' if more_than else ''}"
    last_new = time.monotonic()

    def collect():
        nonlocal last_new
        before = len(found)
        for card in page.evaluate(READ_CARDS_JS):
            found[card["id"]] = card
        if len(found) == before:
            return False
        last_new = time.monotonic()
        print(f"\r  Loaded {len(found):,} of {shown_total} companies...", end="", flush=True)
        return True

    def want_more():
        if stop.requested or (options.max and len(found) >= options.max):
            return False
        return more_than or len(found) < total

    empty_tries = 0
    try:
        collect()
        while want_more():
            if at_bottom(page):
                # Give the next group of companies a few seconds to arrive.
                for _ in range(15):
                    page.wait_for_timeout(200)
                    if collect():
                        empty_tries = 0
                        break
                    if stop.requested:
                        break
                else:
                    empty_tries += 1
                    if empty_tries >= MAX_EMPTY_TRIES:
                        break
                    # Go up a bit and come back down to trigger loading again.
                    page.mouse.wheel(0, -random.randint(500, 900))
                    page.wait_for_timeout(random.randint(400, 900))

            if not want_more() or time.monotonic() - last_new > MAX_SECONDS_WITHOUT_NEW:
                break
            human_scroll(page, options.speed)
            if collect():
                empty_tries = 0
    finally:
        print()


def text_only(route):
    """Load just the page and its styling: no pictures, videos or scripts."""
    request = route.request
    main_page = request.is_navigation_request() and request.frame.parent_frame is None
    if main_page or request.resource_type == "stylesheet":
        route.fallback()
    else:
        route.abort()


def add_team_sizes(list_page, cards, link, speed, stop):
    """Open each company page and note its team size.

    Sets card["team_size"] for every page read. Returns why it gave up early, or "".
    """
    seconds = len(cards) * (0.8 + sum(COMPANY_PAUSE[speed]) / 2000)
    print(f"Opening {len(cards):,} company pages for team size (about {duration(seconds)})...")
    # A fresh tab, so the long list page no longer takes up memory.
    page = list_page.context.new_page()
    list_page.close()
    page.route("**/*", text_only)  # the team size is plain text on the page
    failures = 0
    try:
        for number, card in enumerate(cards, 1):
            if stop.requested:
                break
            print(f"\r  Company {number:,} of {len(cards):,}...", end="", flush=True)
            for _ in range(2):  # one retry if a page does not load
                try:
                    response = page.goto(
                        urljoin(link, card["id"]), wait_until="domcontentloaded", timeout=30_000
                    )
                    status = response.status if response else 0
                    if status in (403, 429):
                        return f"YC refused more pages, error {status}; wait, then use --speed slow"
                    if status >= 500:
                        raise PlaywrightError(f"server error {status}")
                    card["team_size"] = page.evaluate(TEAM_SIZE_JS)
                    break
                except PlaywrightError as error:
                    if "has been closed" in str(error):
                        raise
                    page.wait_for_timeout(3000)
            failures = 0 if "team_size" in card else failures + 1
            if failures >= MAX_FAILURES_IN_A_ROW:
                return "several company pages in a row would not load"
            page.wait_for_timeout(random.randint(*COMPANY_PAUSE[speed]))
        return ""
    finally:
        print()


def duration(seconds):
    seconds = round(seconds)
    if seconds < 90:
        return f"{seconds} seconds"
    return f"{round(seconds / 60)} minutes"


def split_batch(batch):
    """'Summer 2026' -> ('2026', 'Summer'). Other labels stay in the Season column."""
    match = re.fullmatch(r"(Winter|Spring|Summer|Fall)\s+(\d{4})", batch)
    if match:
        return match.group(2), match.group(1)
    return "", batch


def safe_cell(value):
    """Stop Excel from treating scraped text as a formula."""
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


def write_csv(cards, path, team_size):
    tag_count = max((len(card["tags"]) for card in cards), default=0)
    header = ["Company", "Year", "Season", "Location", "Description"]
    if team_size:
        header.append("Team Size")
    header += [f"Tag {number}" for number in range(1, tag_count + 1)]

    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig lets Excel on Windows show accents and symbols correctly.
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        for card in cards:
            year, season = split_batch(card["batch"])
            row = [card["name"], year, season, card["location"], card["description"]]
            if team_size:
                row.append(card.get("team_size", ""))
            row += card["tags"]
            row += [""] * (len(header) - len(row))
            writer.writerow([safe_cell(value) for value in row])


def output_path(link, suffix, name=None):
    if name:
        path = Path(name).expanduser()
        stem = path.name[:-4] if path.name.lower().endswith(".csv") else path.name
        return path.with_name(f"{stem}{suffix}.csv")
    values = " ".join(value for _, value in parse_qsl(urlsplit(link).query))
    label = re.sub(r"[^A-Za-z0-9]+", "-", values).strip("-")[:60] or "all"
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    return OUTPUT_DIR / f"yc_{label}_{stamp}{suffix}.csv"


def save(cards, link, suffix, name, team_size):
    try:
        path = output_path(link, suffix, name)
        write_csv(cards, path, team_size)
    except (OSError, ValueError) as error:
        if not name:
            raise
        print(f"Could not write {name} ({error}). Is it open in Excel?")
        print("Saving to the output folder instead.")
        path = output_path(link, suffix)
        write_csv(cards, path, team_size)
    return path.resolve()


def finish(link, options, found, total, more_than, stopped, problem, team_problem, started):
    """Save what was collected and say how complete it is. Returns an exit code."""
    cards = list(found.values())[: options.max]  # [:None] keeps everything
    if not cards or sum(not card["name"] for card in cards) > len(cards) * 0.1:
        raise ScrapeError("The company cards could not be read. YC may have changed its layout.")

    broke = ""
    if problem:
        closed = "has been closed" in str(problem)
        broke = "the browser was closed" if closed else str(problem).splitlines()[0]

    limit_reached = (
        options.max and len(found) >= options.max and (more_than or options.max < total)
    )
    code, suffix, notes = OK, "", []
    if limit_reached:
        suffix = f"_first{options.max}"
        notes.append(f"Stopped at your limit of {options.max:,}.")
    elif more_than or len(found) < total:
        code = INCOMPLETE
        if stopped:
            notes.append("You stopped it early, so the file has only what had loaded.")
        elif broke:
            notes.append(f"WARNING: it ended early because {broke}.")
        elif more_than:
            notes.append(
                f"WARNING: this link matches more than {total:,} companies, and the page only\n"
                f"loads about {total:,} of them. Add a batch filter and run one batch at a time."
            )
        else:
            notes.append(
                f"WARNING: the page lists {total:,} companies but only {len(found):,} loaded.\n"
                "Check your internet connection and run it again."
            )

    team_size = not options.no_team_size
    if team_size:
        unread = sum("team_size" not in card for card in cards)
        if unread:
            code = INCOMPLETE
            reason = "you stopped it" if stopped else broke or team_problem or "pages did not load"
            notes.append(
                f"WARNING: team size was not read for {unread:,} of {len(cards):,} companies "
                f"({reason}). Those cells are blank."
            )
        elif len(cards) >= 5 and not any(card["team_size"] for card in cards):
            code = INCOMPLETE
            notes.append("WARNING: no team size found on any page. YC may have changed its layout.")

    if code == INCOMPLETE:
        suffix += "_INCOMPLETE"
    path = save(cards, link, suffix, options.out, team_size)
    print(f"Saved {len(cards):,} companies in {duration(time.monotonic() - started)} to:\n  {path}")
    for note in notes:
        print(note)
    return code


def open_browser(playwright, hidden):
    # handle_sigint=False keeps the browser open on Ctrl+C until we have saved.
    browser = playwright.chromium.launch(
        headless=hidden, handle_sigint=False, args=[] if hidden else ["--start-maximized"]
    )
    if hidden:
        context = browser.new_context(viewport={"width": 1366, "height": 900})
    else:
        context = browser.new_context(no_viewport=True)
    return browser, context.new_page()


def scrape(link, options, stop):
    """Scrape one link and save the CSV. Returns an exit code."""
    started = time.monotonic()
    found, problem, team_problem = {}, None, ""
    with sync_playwright() as playwright:
        _, page = open_browser(playwright, options.hidden)
        try:
            print("Opening the page...  (Ctrl+C stops and saves)")
            opened = open_directory(page, link, stop)
            if opened is None:
                print("Stopped before any company loaded, so no file was saved.")
                return FAILED
            total, more_than = opened
            if total == 0:
                print("No companies match this link. Check the spelling of the filters.")
                return FAILED
            scroll_and_collect(page, found, total, more_than, options, stop)
            if not options.no_team_size and not stop.requested:
                cards = list(found.values())[: options.max]
                team_problem = add_team_sizes(page, cards, link, options.speed, stop)
        except Exception as error:  # window closed, connection lost, page crashed
            if not found:
                raise
            problem = error
        # Save before the browser shuts down, so nothing collected can be lost.
        return finish(
            link, options, found, total, more_than, stop.requested, problem, team_problem, started
        )


def run(link, options):
    """Scrape one pasted link. Returns (exit code, whether Ctrl+C was pressed)."""
    clean = normalize_link(link)
    if not clean:
        print(f"That is not a YC directory link. Example:\n  {EXAMPLE_LINK}")
        return FAILED, False
    with StopOnCtrlC() as stop:
        try:
            return scrape(clean, options, stop), stop.requested
        except ScrapeError as error:
            print(f"\nERROR: {error}")
        except PlaywrightError as error:
            if "Executable doesn't exist" in str(error):
                print("\nThe test browser is missing. Run:  py -m playwright install chromium")
            elif "has been closed" in str(error):
                print("\nThe browser was closed before anything loaded, so no file was saved.")
            else:
                print(f"\nERROR: {str(error).splitlines()[0]}")
        except OSError as error:
            print(f"\nERROR: could not save the file: {error}")
        return FAILED, stop.requested


def positive(text):
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError("use a whole number, 1 or more")
    return int(text)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="py scraper.py",
        description="Save the companies on a YC directory link to a CSV file. "
        "Run it without a link to paste links one at a time.",
        epilog="On the command line, keep double quotes around each link. "
        "Ctrl+C during a run stops and saves what has loaded.",
    )
    parser.add_argument("links", nargs="*", metavar="LINK", help="one or more YC directory links")
    parser.add_argument("--max", type=positive, metavar="N", help="stop after N companies")
    parser.add_argument(
        "--speed", choices=list(SPEEDS), default="normal", help="scrolling speed (default: normal)"
    )
    parser.add_argument("--hidden", action="store_true", help="do not show the browser window")
    parser.add_argument(
        "--no-team-size",
        action="store_true",
        help="skip the company pages: much faster, but no Team Size column",
    )
    parser.add_argument(
        "--out", metavar="FILE", help="CSV file name (default: a new file in the output folder)"
    )
    return parser


def split_line(line, parser, defaults):
    """Turn 'LINK --max 5' typed at the prompt into (link, options)."""
    match = re.search(r"(?:^|\s)--[a-z]", line)
    link, extra = (line[: match.start()], line[match.start() :]) if match else (line, "")
    words = [word.strip("\"'") for word in shlex.split(extra, posix=False)]
    options = parser.parse_args(words, argparse.Namespace(**vars(defaults)))
    return link.strip(), options


def paste_links(parser, defaults):
    print("YC company scraper. Paste a link and press Enter.")
    print("Options can follow the link, for example:  LINK --max 50 --speed fast")
    print("Type help to see them, quit to leave. Ctrl+C during a run stops and saves.")
    while True:
        line = input("\nlink> ").strip()
        if not line:
            continue
        if line.lower() in ("quit", "exit", "q"):
            return
        if line.lower() == "help":
            parser.print_help()
            continue
        try:
            link, options = split_line(line, parser, defaults)
        except SystemExit:  # argparse has already printed what was wrong
            continue
        except ValueError:
            print("Check the quotes in that line.")
            continue
        run(link, options)


def main():
    parser = build_parser()
    args = parser.parse_args()
    if not args.links:
        if args.out:
            parser.error("put --out after a link")
        paste_links(parser, args)
        return OK
    if args.out and len(args.links) > 1:
        parser.error("--out works with one link at a time")

    worst = OK
    for link in args.links:
        code, stopped = run(link, args)
        worst = FAILED if FAILED in (worst, code) else max(worst, code)
        if stopped:
            break
    return worst


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nBye.")
