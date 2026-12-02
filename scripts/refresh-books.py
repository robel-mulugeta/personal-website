"""Refresh the Books page from Robel's Goodreads shelves.

Run from any directory with Python 3: python3 scripts/refresh-books.py
"""

from concurrent.futures import ThreadPoolExecutor
from html import escape
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import urlencode, urlparse
from urllib.request import urlopen


ENDPOINT = "https://www.goodreads.com/review/grid_widget/77664693"
PAGE = Path(__file__).resolve().parents[1] / "books" / "index.html"
SHELVES = {
    "Currently reading": ("currently-reading", [("date_added", "d")]),
    "Read": ("read", [("date_added", "d")]),
    # The widget caps responses at 200 books. Alternate sorts expose more titles.
    "Want to read": (
        "to-read",
        [(sort, order) for sort in ("date_added", "title", "author") for order in ("d", "a")],
    ),
}
START = "      <!-- Goodreads books start -->"
END = "      <!-- Goodreads books end -->"


class GoodreadsWidget(HTMLParser):
    def __init__(self):
        super().__init__()
        self.books = {}

    def handle_starttag(self, tag, attributes):
        if tag != "a":
            return
        attrs = dict(attributes)
        path = urlparse(attrs.get("href", "")).path
        review = re.fullmatch(r"/review/show/(\d+)", path)
        title = attrs.get("title", "").replace("\\'", "'").strip()
        if review and title:
            self.books[review[1]] = title


def fetch_books(request):
    shelf, sort, order = request
    query = urlencode(dict(shelf=shelf, sort=sort, order=order, num_books=200))
    with urlopen(f"{ENDPOINT}?{query}", timeout=30) as response:
        script = response.read().decode("utf-8")
    if "gr_grid_container" not in script:
        raise ValueError(f"Goodreads returned an unexpected response for {shelf}")
    parser = GoodreadsWidget()
    parser.feed(re.sub(r'\\+([/"])', r'\1', script))
    return parser.books


def refresh():
    sections = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for label, (shelf, orders) in SHELVES.items():
            books = {}
            for result in pool.map(fetch_books, [(shelf, *order) for order in orders]):
                books.update(result)
            if not books:
                continue
            links = []
            for title in sorted(books.values(), key=str.casefold):
                query = urlencode({"k": title, "i": "stripbooks"})
                url = escape(f"https://www.amazon.com/s?{query}", quote=True)
                links.append(f'          <li><a href="{url}">{escape(title)}</a></li>')
            sections.extend([
                f'      <section id="{shelf}">',
                f"        <h2>{label}</h2>",
                '        <ul class="investments__list">',
                *links,
                "        </ul>",
                "      </section>",
            ])
            print(f"{label}: {len(books)}")

    if not sections:
        raise ValueError("Goodreads returned no books across all shelves")
    page = PAGE.read_text(encoding="utf-8")
    before, rest = page.split(START, 1)
    _, after = rest.split(END, 1)
    PAGE.write_text("\n".join([before + START, *sections, END + after]), encoding="utf-8")


if __name__ == "__main__":
    refresh()
