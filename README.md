# YC company scraper (Windows terminal)

Paste a YC directory link. A test browser opens, scrolls to the bottom like a person,
and every company card is saved to a CSV file.

## Setup (once)

1. Right-click `yc-scraper.zip` and choose **Extract All**.
2. Open a terminal in the extracted folder: open the folder in File Explorer, click the
   address bar, type `cmd`, press Enter.
3. Only if you don't have Python 3.10 or newer:
   ```
   winget install 9NQ7512CXL7T
   ```
   Close the terminal, open it again in the folder, type `python`, let it finish, then type `exit()`.
4. Install what the scraper needs:
   ```
   py -m pip install -r requirements.txt
   py -m playwright install chromium
   ```

If `py` is not recognised, type `python` instead.

## Use

**Paste links one at a time**
```
py scraper.py
```
At `link>`, paste your link (Ctrl+V or right-click) and press Enter. Type `quit` to leave.

**Or give the link in the command** (keep the double quotes)
```
py scraper.py "https://www.ycombinator.com/companies?batch=Summer%202026"
```

Several links, one after another: `py scraper.py "LINK1" "LINK2"`

## Controls

| Add this | What it does |
|---|---|
| `--max 50` | Stop after 50 companies |
| `--speed slow` or `--speed fast` | Scrolling speed (normal if left out) |
| `--hidden` | Work without showing the browser |
| `--out mylist.csv` | Choose the file name (saved in the folder you are in) |
| `--help` | List the options |

Options go after the link, in the command or at `link>`:
```
link> https://www.ycombinator.com/companies?batch=Summer%202026 --max 20 --speed slow
```

**Ctrl+C** while it is scrolling stops it and saves what has loaded.
At the `link>` prompt, Ctrl+C leaves.

## The CSV

Without `--out`, files go in the **output** folder.

Columns: `Company, Year, Season, Location, Description, Tag 1, Tag 2, ...`

- A file ending in `_INCOMPLETE` does not have every company (you stopped it, something
  went wrong, or the link has more than the page will load). The terminal says which.
- A file ending in `_first50` stopped at your `--max` limit.
- Labels that are not a normal batch (for example `IK12`) go in **Season**, with Year blank.
- A value starting with `=`, `+`, `-` or `@` gets an apostrophe in front, so Excel does not read it as a formula.
- Two rows with the same company name can be two different companies.

## Good to know

- The YC page loads at most about **1,000** companies for one link. Add a batch filter to stay under that.
- YC's robots.txt asks automated tools not to crawl filtered links. Run it occasionally rather than
  in a loop, and check YC's terms before using the data for business.
- If YC changes its page design, the scraper stops with an error message. Send it to me to fix.
