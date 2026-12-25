#!/usr/bin/env python3
"""
Search the akj.org magazines (Sooraa, So Kahiyat hae Sooraa, Vangaar) for names and topics.

SETUP (once)
  1. pip install requests pymupdf
  2. Install Tesseract OCR:
       Windows: https://github.com/UB-Mannheim/tesseract/wiki
       Mac:     brew install tesseract
       Linux:   sudo apt install tesseract-ocr

RUN
  python akj_magazine_search.py --test          try 3 issues first
  python akj_magazine_search.py                 everything (stop with Ctrl+C, rerun to resume)
  python akj_magazine_search.py --search-only   search again, without touching akj.org
  python akj_magazine_search.py --have FOLDER   reuse magazine PDFs you already have

ON GITHUB: use the workflow file akj-magazine-search.yml, which runs this with --github.

RESULTS: akj_magazines/results.html and akj_magazines/results.csv

HOW IT STAYS GENTLE ON AKJ.ORG
  One download at a time, a long pause between files, a speed cap, robots.txt respected,
  each PDF fetched only once, and it stops by itself if the site seems to be struggling.
  Reading and searching the pages happens entirely on your computer.
"""
import argparse, csv, email.utils, html, json, os, random, re, shutil, subprocess, sys, threading, time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

try:
    import requests
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz              # older PyMuPDF
except ImportError:
    sys.exit("Please run this first:  pip install requests pymupdf")

# ------------------------------------------------------------------ settings
PAUSE_SECONDS = 20          # pause between downloads (a random 0-10 seconds is added)
MAX_KB_PER_SECOND = 500     # download speed cap
STOP_AFTER_FAILURES = 3     # stop after this many failures in a row
OCR_DPI = 300
OUT = Path("akj_magazines")

# ------------------------------------------------------------------ what to search for
# name:   words that must appear next to each other. Each word lists its spellings.
# near:   words that make a match a "best match" if found close by. Without one of them,
#         the match goes under "to check". An empty list means every match is a best match.
# before / after: how many words either side to look for a "near" word.
# never:  similar-looking names that must not be matched.
# Small spelling and scanning differences are allowed for automatically.
SINGH = ["ਸਿੰਘ", "ਸਿੰਹ", "singh"]
DOCTOR = ["ਡਾਕਟਰ", "ਡਾ", "ਡਾਕਟਰ ", "dr", "doctor"]
MASTER = ["ਮਾਸਟਰ", "ਮਾ", "master"]

SEARCHES = [
    dict(title="Bau / Babbu Mal Singh", name=[["ਮੱਲ", "ਮਲ", "mal", "mall"], SINGH],
         near=["ਬਾਊ", "ਬਾਉ", "ਬਾਓ", "ਬਾਵੂ", "ਬਾਬੂ", "ਬੱਬੂ", "bau", "bao", "babu", "babbu", "baboo"], before=3, after=0),
    dict(title="Darshan Singh Beera / Bira", name=[["ਦਰਸ਼ਨ", "darshan"], SINGH],
         near=["ਬੀੜਾ", "ਬੀਰਾ", "ਬੀੜ੍ਹਾ", "ਬਿਰਾ", "ਵੀਰਾ", "beera", "bira", "birha"], before=1, after=4),
    dict(title="Ram Singh", name=[["ਰਾਮ", "ram"], SINGH], near=[]),
    dict(title="Dr Surinder Singh", name=[["ਸੁਰਿੰਦਰ", "ਸੁਰਿੰਦ੍ਰ", "ਸੁਰੇਂਦਰ", "surinder", "surindar"], SINGH],
         near=DOCTOR, before=3, after=0, never=["ਸੁੰਦਰ"]),
    dict(title="Atma Singh", name=[["ਆਤਮਾ", "ਆਤਮ", "atma", "aatma"], SINGH], near=[]),
    dict(title="Master Sundar Singh", name=[["ਸੁੰਦਰ", "sundar", "sunder"], SINGH], near=MASTER, before=3, after=0),
    dict(title="Master Joginder Singh", name=[["ਜੋਗਿੰਦਰ", "ਜੁਗਿੰਦਰ", "ਜੋਗਿੰਦ੍ਰ", "joginder", "jogindar"], SINGH],
         near=MASTER, before=3, after=0),
    dict(title="Dr Basant Singh", name=[["ਬਸੰਤ", "basant"], SINGH], near=DOCTOR, before=3, after=0),
    dict(title="Fauja Singh", name=[["ਫੌਜਾ", "ਫ਼ੌਜਾ", "fauja", "fouja", "phauja"], SINGH], near=[]),
    dict(title="Amrit Sanchar", name=[["ਅੰਮ੍ਰਿਤ", "ਅੰਮ੍ਰਿਤੁ", "ਅਮ੍ਰਿਤ", "amrit"], ["ਸੰਚਾਰ", "ਸੰਚਾਰਾਂ", "sanchar", "sanchaar", "sinchar"]],
         near=[], gap=1),
    dict(title="Gursharan Singh Bittu", name=[["ਗੁਰਸ਼ਰਨ", "ਗੁਰਸ਼ਰਣ", "gursharan", "gursharn"], SINGH],
         near=["ਬਿੱਟੂ", "ਬਿਟੂ", "bittu", "bitu"], before=1, after=4, never=["ਗੁਰਚਰਨ", "gurcharan"]),
    dict(title="Committee", name=[["ਕਮੇਟੀ", "ਕਮੇਟੀਆਂ", "ਕੁਮੇਟੀ", "committee", "committees"]],
         near=["ਜਥਾ", "ਜਥੇ", "ਜੱਥਾ", "ਜੱਥੇ", "ਕੀਰਤਨੀ", "ਅਖੰਡ", "jatha", "keertani", "kirtani", "akj"], before=8, after=8),
]

# ------------------------------------------------------------------ matching
WORD = re.compile(r"[\u0A01-\u0A5E\u0A70-\u0A75\u200c\u200d]+|[A-Za-z]+")
DROP = dict.fromkeys(map(ord, "\u0A01\u0A02\u0A03\u0A3C\u0A4D\u0A70\u0A71\u0A75\u200c\u200d"))
FOLD = str.maketrans({"ਣ": "ਨ", "ੜ": "ਰ", "ਊ": "ਉ", "ਓ": "ਉ", "ੂ": "ੁ"})


def simplify(word):
    """Remove marks that are often misread or spelt differently (bindi, tippi, addak, nukta...)."""
    return unicodedata.normalize("NFD", word.strip().lower()).translate(DROP).translate(FOLD)


def one_edit_apart(a, b):
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i + 1:] == b[i + 1:] if len(a) == len(b) else a[i:] == b[i + 1:]


def fits(word, options, never):
    if word in options:
        return True
    if word in never or not word:
        return False
    for o in options:
        # Short words must match exactly; "Singh" is the exception as it is misread so often.
        if (len(o) >= 4 or o == "ਸਿਘ") and len(word) >= 3 and word[0] == o[0] and one_edit_apart(word, o):
            return True
    return False


def prepare(s):
    return dict(title=s["title"],
                name=[{simplify(w) for w in part} for part in s["name"]],
                near={simplify(w) for w in s["near"]}, before=s.get("before", 0), after=s.get("after", 0),
                gap=s.get("gap", 0), never={simplify(w) for w in s.get("never", [])})


def match_at(words, i, s):
    """Return the index just past the match starting at word i, or None."""
    parts = s["name"]
    if len(parts) > 1 and words[i] in {a + b for a in parts[0] for b in parts[1]}:
        return i + 1                                    # two words run together
    if not fits(words[i], parts[0], s["never"]):
        return None
    j = i + 1
    for part in parts[1:]:
        for k in range(j, min(j + 1 + s["gap"], len(words))):
            if fits(words[k], part, s["never"]):
                j = k + 1
                break
        else:
            return None
    return j


def search_page(text, searches):
    spans = [(m.start(), m.end()) for m in WORD.finditer(text)]
    words = [simplify(text[a:b]) for a, b in spans]
    found = {}
    for s in searches:
        for i in range(len(words)):
            end = match_at(words, i, s)
            if end is None:
                continue
            around = words[max(0, i - s["before"]):i] + words[end:end + s["after"]]
            best = not s["near"] or any(w in s["near"] for w in around)
            hit = found.setdefault(s["title"], dict(best=False, count=0, snippet=None))
            hit["count"] += 1
            if hit["snippet"] is None or (best and not hit["best"]):
                a, b = spans[i][0], spans[end - 1][1]
                left, right = spans[max(0, i - 14)][0], spans[min(len(spans) - 1, end + 16)][1]
                hit["snippet"] = [" ".join(t.split()) for t in (text[left:a], text[a:b], text[b:right])]
            hit["best"] = hit["best"] or best
    return found


# ------------------------------------------------------------------ downloading, gently
class SiteStruggling(Exception):
    pass


class Site:
    def __init__(self, base, pause):
        self.base, self.pause, self.last, self.failures = base.rstrip("/"), pause, None, 0
        self.host = urlsplit(self.base).netloc.lower()
        self.s = requests.Session()
        self.s.headers.clear()
        self.s.headers.update({"User-Agent": "Mozilla/5.0 (GurmatKhajana archive search)",
                               "Accept-Encoding": "identity", "Connection": "close"})
        self.robots = RobotFileParser()
        r = self.get(self.base + "/robots.txt", check=False)
        self.robots.parse(r.text.splitlines() if r is not None else [])

    def wait(self):
        if self.last is not None:
            gap = self.pause + random.uniform(0, self.pause / 2)
            time.sleep(max(0, self.last + gap - time.monotonic()))

    def failed(self, why, retry_after=None):
        self.failures += 1
        print(f"      problem: {why}")
        if self.failures >= STOP_AFTER_FAILURES:
            raise SiteStruggling(why)
        delay = max(self.pause * 3 * self.failures, retry_after or 0)
        if delay > 3600:
            raise SiteStruggling(f"the site asked us to wait {int(delay / 60)} minutes")
        print(f"      waiting {int(delay)} seconds before trying again")
        time.sleep(delay)

    def get(self, url, save_to=None, check=True):
        """Fetch one address. Returns None if it does not exist or may not be fetched."""
        if check and not self.robots.can_fetch(self.s.headers["User-Agent"], url):
            print("      skipped: robots.txt does not allow it")
            return None
        for attempt in range(2):         # then move on; a rerun tries this file again
            self.wait()
            try:
                with self.s.get(url, stream=save_to is not None, timeout=(30, 120)) as r:
                    if r.status_code == 429 or r.status_code >= 500 or r.status_code == 403:
                        why, retry = f"site replied {r.status_code}", retry_seconds(r.headers.get("Retry-After"))
                    elif r.status_code != 200:
                        self.failures = 0
                        return None
                    else:
                        if save_to is not None:
                            self.save(r, save_to)
                        self.failures = 0
                        return r
            except (requests.RequestException, OSError) as e:
                if isinstance(e, OSError) and not isinstance(e, requests.RequestException):
                    raise                                # e.g. disk full: not the site's fault
                why, retry = type(e).__name__, None
            finally:
                self.last = time.monotonic()
            self.failed(why, retry)
        return None

    def save(self, r, path):
        part = path.with_name(path.name + ".part")
        start, size = time.monotonic(), 0
        with open(part, "wb") as f:
            for chunk in r.iter_content(64 * 1024):
                f.write(chunk)
                size += len(chunk)
                ahead = size / (MAX_KB_PER_SECOND * 1024) - (time.monotonic() - start)
                if ahead > 0:
                    time.sleep(ahead)
        expected = r.headers.get("Content-Length")
        if expected and not r.headers.get("Content-Encoding") and int(expected) != size:
            part.unlink()
            raise requests.ConnectionError("download was cut short")
        part.replace(path)


def retry_seconds(value):
    if not value:
        return None
    if value.isdigit():
        return int(value)
    try:
        return max(0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def describe(name):
    year = re.search(r"(19|20)\d\d", name)
    year = int(year.group()) if year else 0
    month = re.search(r"[_-](" + "|".join(MONTHS) + ")", name.lower())
    month = MONTHS.index(month.group(1)) + 1 if month else 0
    low = name.lower()
    mag = "So Kahiyat hae Sooraa" if low.startswith("sok") else "Vangaar" if "vangaar" in low else "Sooraa"
    when = f"{MONTHS[month - 1].title() + ' ' if month else ''}{year or ''}".strip()
    return dict(label=f"{mag} {when}".strip(), sort=[year, month, name])


def list_issues(site):
    page = site.get(site.base + "/magazines.php")
    if page is None:
        sys.exit("Could not open the magazines page on akj.org.")
    issues, names = {}, set()
    for href in re.findall(r"""href\s*=\s*["']([^"']+?\.pdf)["'?#]""", page.text, re.I):
        parts = urlsplit(urljoin(site.base + "/", html.unescape(href).strip()))
        same = parts.netloc.lower().removeprefix("www.") == site.host.removeprefix("www.")
        if not same or "/magazines/" not in parts.path.lower():
            continue
        path = unquote(parts.path)
        key = path.lower()
        if key in issues:
            continue
        name = re.sub(r'[<>:"/\\|?*]', "_", path.rsplit("/", 1)[-1])
        if name.lower() in names:
            name = f"{len(issues)}_{name}"
        names.add(name.lower())
        issues[key] = dict(url=site.base + quote(path), file=name, **describe(name))
    if not issues:
        sys.exit("No magazine PDFs found: the akj.org page layout may have changed.")
    return sorted(issues.values(), key=lambda x: x["sort"])


def is_pdf(path):
    try:
        with open(path, "rb") as f:
            return b"%PDF" in f.read(1024)
    except OSError:
        return False


def download_all(site, issues, have):
    todo = []
    for it in issues:
        target = OUT / "pdf" / it["file"]
        if is_pdf(target):
            continue
        if have.get(it["file"].lower()):
            shutil.copy2(have[it["file"].lower()], target)
            continue
        todo.append((it, target))
    print(f"{len(issues)} issues listed, {len(issues) - len(todo)} already here, {len(todo)} to download.")
    if todo:
        hours = len(todo) * site.pause * 1.25 / 3600
        print(f"The pauses alone will take about {hours:.1f} hours. You can stop with Ctrl+C and rerun to resume.")
    for n, (it, target) in enumerate(todo, 1):
        print(f"  [{n}/{len(todo)}] {it['label']}")
        if site.get(it["url"], save_to=target) is None:
            print("      not available, moving on")
        elif not is_pdf(target):
            print("      not a real PDF, ignored")
            target.unlink()


# ------------------------------------------------------------------ reading the pages (on this computer)
def find_tesseract():
    for c in (shutil.which("tesseract"), r"C:\Program Files\Tesseract-OCR\tesseract.exe",
              os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
              "/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"):
        if c and Path(c).exists():
            return c
    sys.exit("Tesseract OCR is not installed. See SETUP at the top of this script.")


def get_language_data():
    folder = OUT / "tessdata"
    folder.mkdir(exist_ok=True)
    for lang in ("pan", "eng"):
        target = folder / f"{lang}.traineddata"
        if target.exists():
            continue
        print(f"Downloading {'Punjabi' if lang == 'pan' else 'English'} reading data from GitHub (once)...")
        r = requests.get(f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/{lang}.traineddata", timeout=120)
        r.raise_for_status()
        part = target.with_suffix(".part")
        part.write_bytes(r.content)
        part.replace(target)
    return folder.resolve()


PDF_LOCK = threading.Lock()     # PyMuPDF must be used by one thread at a time


def read_page(doc, number, tesseract, data):
    try:
        with PDF_LOCK:
            page = doc[number]
            # Keep very large scans to a sensible size
            dpi = min(OCR_DPI, int(5000 * 72 / max(page.rect.width, page.rect.height, 1)))
            png = page.get_pixmap(dpi=max(dpi, 50), colorspace=fitz.csGRAY).tobytes("png")
        r = subprocess.run([tesseract, "stdin", "stdout", "--tessdata-dir", str(data), "-l", "pan+eng"],
                           input=png, capture_output=True, timeout=300,
                           env={**os.environ, "OMP_THREAD_LIMIT": "1"})
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, RuntimeError, ValueError):
        return None


def text_file(it):
    return OUT / "text" / (it["file"] + ".json")


def load_text(it):
    try:
        return json.loads(text_file(it).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_all(issues, workers, quiet=False):
    todo = []
    for it in issues:
        pages = load_text(it)
        if (OUT / "pdf" / it["file"]).exists() and (pages is None or None in pages):
            todo.append((it, pages))
    if not todo:
        return
    tesseract, data = find_tesseract(), get_language_data()
    if not quiet:
        print(f"Reading {len(todo)} issues on this computer. This does not use akj.org.")
    with ThreadPoolExecutor(workers) as pool:
        for n, (it, old) in enumerate(todo, 1):
            start = time.monotonic()
            try:
                doc = fitz.open(OUT / "pdf" / it["file"])
                count = len(doc)
            except Exception as e:
                print(f"  [{n}/{len(todo)}] {it['label']}: damaged PDF ({type(e).__name__})")
                continue
            old = old if old and len(old) == count else [None] * count
            jobs = [None if t is not None else pool.submit(read_page, doc, i, tesseract, data) for i, t in enumerate(old)]
            try:
                pages = [t if j is None else j.result() for t, j in zip(old, jobs)]
            except KeyboardInterrupt:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            doc.close()
            part = text_file(it).with_suffix(".part")
            part.write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
            part.replace(text_file(it))
            print(f"  {'read' if quiet else f'[{n}/{len(todo)}]'} {it['label']}: {count} pages, {time.monotonic() - start:.0f} seconds")


def run_on_github(site, issues, hours):
    """Download, read and delete one issue at a time. Returns True if time ran out with work left."""
    deadline = time.monotonic() + hours * 3600
    todo = [it for it in issues if load_text(it) is None]
    print(f"{len(issues)} issues listed, {len(issues) - len(todo)} already read, {len(todo)} to go.")
    for n, it in enumerate(todo, 1):
        if time.monotonic() > deadline:
            print(f"Time is up for this part, {len(todo) - n + 1} issues left.")
            return True
        print(f"[{n}/{len(todo)}] {it['label']}")
        target = OUT / "pdf" / it["file"]
        if site.get(it["url"], save_to=target) is None:
            print("      not available, moving on")
            continue
        if is_pdf(target):
            read_all([it], os.cpu_count() or 2, quiet=True)
        else:
            print("      not a real PDF, ignored")
        target.unlink()
    return False


# ------------------------------------------------------------------ results
CSS = """body{font:16px/1.6 system-ui,'Noto Sans Gurmukhi',sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#222}
h2{margin-top:2.5rem;border-bottom:2px solid #d4a42c}.hit{padding:.7rem 0;border-bottom:1px solid #ddd}
mark{background:#ffe08a}.note{color:#555}summary{cursor:pointer;margin:1rem 0;font-weight:600}nav a{margin-right:1rem;white-space:nowrap}"""


def write_results(issues):
    searches = [prepare(s) for s in SEARCHES]
    results = {s["title"]: [] for s in SEARCHES}
    read, unread, bad_pages = 0, [], 0
    for it in issues:
        pages = load_text(it)
        if pages is None:
            unread.append(it["label"] + f" ({it['file']})")
            continue
        read += 1
        for number, text in enumerate(pages, 1):
            if text is None:
                bad_pages += 1
                continue
            for title, hit in search_page(text, searches).items():
                results[title].append(dict(it, page=number, **hit))

    with open(OUT / "results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Search", "Match", "Issue", "PDF page", "Times on page", "Text", "File", "Link"])
        for title, hits in results.items():
            for h in sorted(hits, key=lambda h: not h["best"]):
                w.writerow([title, "Best" if h["best"] else "To check", h["label"], h["page"], h["count"],
                            " ".join(h["snippet"]), h["file"], f"{h['url']}#page={h['page']}"])

    e = html.escape

    def show(h):
        a, m, b = map(e, h["snippet"])
        link = "pdf/" + quote(h["file"]) if (OUT / "pdf" / h["file"]).exists() else h["url"]
        return (f'<div class="hit"><a href="{e(link)}#page={h["page"]}"><b>{e(h["label"])}</b>, PDF page {h["page"]}</a>'
                f'<div>…{a} <mark>{m}</mark> {b}…</div></div>')

    out = [f'<!doctype html><html lang="en"><meta charset="utf-8"><title>AKJ magazine search</title><style>{CSS}</style>',
           "<h1>AKJ magazine search</h1>",
           f'<p class="note">{read} of {len(issues)} issues searched. {bad_pages} pages could not be read. '
           "Links open the page in the PDF. The text is machine-read, so check the page before quoting it.</p><nav>"]
    out += [f'<a href="#s{i}">{e(t)} ({len(h)})</a>' for i, (t, h) in enumerate(results.items())]
    out.append("</nav>")
    print("\nPages found (best matches / to check):")
    for i, (title, hits) in enumerate(results.items()):
        best, check = [h for h in hits if h["best"]], [h for h in hits if not h["best"]]
        print(f"  {title:<28}{len(best):>5} /{len(check):>5}")
        out.append(f'<h2 id="s{i}">{e(title)}</h2><p class="note">{len(best)} best matches, {len(check)} to check</p>')
        out += map(show, best)
        if check:
            out.append(f"<details><summary>To check ({len(check)})</summary>{''.join(map(show, check))}</details>")
    if unread:
        out.append(f"<h2>Issues not searched</h2><ul>{''.join(f'<li>{e(u)}</li>' for u in unread)}</ul>")
    (OUT / "results.html").write_text("\n".join(out), encoding="utf-8")
    print(f"\n{read} of {len(issues)} issues searched.\nOpen {(OUT / 'results.html').resolve()}")


def main():
    p = argparse.ArgumentParser(description="Search the akj.org magazines.")
    p.add_argument("--test", action="store_true", help="only 3 issues")
    p.add_argument("--search-only", action="store_true", help="search what is already here, no akj.org")
    p.add_argument("--have", metavar="FOLDER", help="folder of magazine PDFs you already have")
    p.add_argument("--github", action="store_true", help="for GitHub Actions: do not keep the PDFs, stop at --hours")
    p.add_argument("--hours", type=float, default=5, help="time limit used with --github")
    p.add_argument("--pause", type=float, default=PAUSE_SECONDS, help="seconds between downloads")
    p.add_argument("--base", default="https://www.akj.org", help=argparse.SUPPRESS)
    a = p.parse_args()
    if a.base == "https://www.akj.org":
        a.pause = max(a.pause, 5)
    if a.have and not Path(a.have).is_dir():
        sys.exit(f"Folder not found: {a.have}")
    for d in ("pdf", "text"):
        (OUT / d).mkdir(parents=True, exist_ok=True)
    fitz.TOOLS.mupdf_display_errors(False)
    listing = OUT / "issues.json"

    if a.search_only:
        if not listing.exists():
            sys.exit("Nothing downloaded yet. Run without --search-only first.")
        issues = json.loads(listing.read_text(encoding="utf-8"))
    else:
        find_tesseract()                     # fail now, not after hours of downloading
        try:
            site = Site(a.base, a.pause)
            issues = list_issues(site)
            listing.write_text(json.dumps(issues, ensure_ascii=False), encoding="utf-8")
            if a.test:
                issues = [issues[0], issues[len(issues) // 2], issues[-1]] if len(issues) > 3 else issues
            if a.github:
                more = run_on_github(site, issues, a.hours)
                if more and os.environ.get("GITHUB_OUTPUT"):
                    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                        f.write("more=true\n")
                write_results(issues)
                return
            have = {f.name.lower(): f for f in Path(a.have).rglob("*") if f.suffix.lower() == ".pdf"} if a.have else {}
            download_all(site, issues, have)
        except SiteStruggling as why:
            if a.github:
                print(f"::warning::akj.org was having trouble ({why}), so the search stopped early. Run it again tomorrow.")
            print(f"\nStopped contacting akj.org to protect it ({why}). Try again tomorrow; it will resume.")
            if not listing.exists():
                return
            issues = json.loads(listing.read_text(encoding="utf-8"))
        read_all(issues, max(1, (os.cpu_count() or 2) - 1))
    write_results(issues)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to carry on from here.")
        sys.stdout.flush()
        os._exit(1)
