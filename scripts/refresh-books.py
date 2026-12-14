"""Regenerate the reading list from Goodreads. Run with Python 3."""

from concurrent.futures import ThreadPoolExecutor
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from time import sleep, time_ns
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import urlopen


LIVE_PAGE = "https://robelm.com/books/"
FETCH_ATTEMPTS = 3
# A refresh that loses more than this share of the live list is treated as a Goodreads glitch.
MAX_DROP = 0.10
PROFILE = "https://www.goodreads.com/user/show/77664693-robel"
ENDPOINT = "https://www.goodreads.com/review/custom_widget/77664693"
PAGE = Path(__file__).resolve().parents[1] / "books" / "index.html"
CATEGORIES = Path(__file__).with_name("book-categories.json")
SHELVES = ("currently-reading", "read", "to-read")
SORTS = ("title", "author", "avg_rating", "num_pages", "date_pub", "isbn", "num_ratings")
EXCLUDED_BOOK_IDS = {"108428", "18050143", "19484387", "205369", "25330108", "32828189", "33673918", "39859874", "52979663", "635635", "66933"}
START = "      <!-- Goodreads books start -->"
END = "      <!-- Goodreads books end -->"


class GoodreadsWidget(HTMLParser):
    def __init__(self):
        super().__init__()
        self.books = {}
        self.book = None
        self.author = None

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "div" and attrs.get("class", "").startswith("gr_custom_each_container_"):
            self.finish_book()
            self.book = {}
        if self.book is None:
            return
        if tag == "a":
            path = urlparse(attrs.get("href", "")).path
            review = re.fullmatch(r"/review/show/(\d+)", path)
            if review and attrs.get("title"):
                self.book.update(review=review[1], title=attrs["title"].strip())
            if path.startswith("/author/show/"):
                self.author = []
        if tag == "img":
            cover = re.search(r"/(\d+)\._[^/]+\.jpg", attrs.get("src", ""))
            if cover:
                self.book["id"] = cover[1]

    def handle_data(self, data):
        if self.author is not None:
            self.author.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.author is not None:
            self.book["author"] = "".join(self.author).strip()
            self.author = None

    def finish_book(self):
        if self.book and self.book.get("review"):
            self.books[self.book["review"]] = self.book
        self.book = None


def fetch(url):
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            with urlopen(url, timeout=30) as response:
                return response.read().decode("utf-8")
        except HTTPError as error:
            if (error.code != 429 and error.code < 500) or attempt == FETCH_ATTEMPTS:
                raise
        except (URLError, TimeoutError, ConnectionError):
            if attempt == FETCH_ATTEMPTS:
                raise
        sleep(2 ** attempt)


def fetch_books(request):
    widget_id, shelf, sort, order = request
    query = urlencode(dict(widget_id=widget_id, shelf=shelf, sort=sort, order=order, num_books=100))
    script = fetch(f"{ENDPOINT}?{query}")
    if "gr_custom_container_" not in script or f"?shelf={shelf}&amp;" not in script:
        raise ValueError(f"Goodreads returned an unexpected response for {shelf}")
    parser = GoodreadsWidget()
    parser.feed(re.sub(r"""\\+([/'"])""", r"\1", script))
    parser.finish_book()
    return parser.books


def load_shelves():
    total = re.search(r"<title>[^<]*\(([\d,]+) books?\)", fetch(PROFILE))
    if not total:
        raise ValueError("Could not verify the Goodreads library count")
    expected = int(total[1].replace(",", ""))
    shelves = {shelf: {} for shelf in SHELVES}
    # Goodreads caches custom widgets by ID. Use a new ID for each view.
    widget_ids = iter(range(time_ns() // 1_000_000, time_ns() // 1_000_000 + 1000))

    def pull(pool, views):
        requests = [(next(widget_ids), *view) for view in views]
        for (_, shelf, _, _), books in zip(requests, pool.map(fetch_books, requests)):
            shelves[shelf].update(books)
            if len(books) == 100:
                large_shelves.add(shelf)

    large_shelves = set()
    with ThreadPoolExecutor(max_workers=8) as pool:
        pull(pool, [(shelf, "date_added", order) for shelf in SHELVES for order in ("a", "d")])
        if sum(map(len, shelves.values())) < expected:
            pull(pool, [
                (shelf, sort, order) for shelf in SHELVES if shelf in large_shelves
                for sort in SORTS for order in ("a", "d")
            ])
        # Try additional samples when sorted views leave gaps in a large shelf.
        for _ in range(6):
            if sum(map(len, shelves.values())) >= expected:
                break
            pull(pool, [
                (shelf, "random", order) for shelf in SHELVES if shelf in large_shelves
                for order in ("a", "d", "a", "d")
            ])

    reviews = set().union(*(books.keys() for books in shelves.values()))
    if len(reviews) != expected or sum(map(len, shelves.values())) != expected:
        raise ValueError(f"Goodreads exposed {len(reviews)} of {expected} books. Keeping the previous list.")
    return [book for shelf in shelves.values() for book in shelf.values()]


class UnverifiedBook(ValueError):
    pass


def resolve_missing_metadata(book):
    if book.get("id") and book.get("author"):
        return

    query = urlencode({"format": "json", "q": book["title"]})
    matches = json.loads(fetch(f"https://www.goodreads.com/book/auto_complete?{query}"))
    exact = [
        match for match in matches
        if match.get("title", "").casefold() == book["title"].casefold()
        and (not book.get("id") or match.get("bookId") == book["id"])
        and (not book.get("author") or match.get("author", {}).get("name") == book["author"])
    ]
    exact_title = [match for match in exact if match["title"] == book["title"]]
    if len(exact_title) == 1:
        exact = exact_title
    if len(exact) != 1:
        raise UnverifiedBook(f"Could not verify the Goodreads book ID and author for {book['title']}")
    book["id"] = exact[0]["bookId"]
    book["author"] = exact[0]["author"]["name"]


def build_book_list():
    books = load_shelves()
    categories = json.loads(CATEGORIES.read_text(encoding="utf-8"))
    category_by_id = {book_id: category for category, ids in categories.items() for book_id in ids}
    sections = {category: [] for category in (*categories, "Other Books")}
    skipped = []
    for book in sorted(books, key=lambda entry: entry["title"].casefold()):
        if "prison abolition" in " ".join(book["title"].casefold().split()):
            continue
        try:
            resolve_missing_metadata(book)
        except UnverifiedBook as error:
            skipped.append(book["title"])
            print(f"::warning title=Skipped Goodreads book::{error}. Skipping it.")
            continue
        book_id = book["id"]
        if book_id in EXCLUDED_BOOK_IDS:
            continue
        title = escape(book["title"])
        author = escape(book["author"])
        category = category_by_id.get(book_id, "Other Books")
        sections[category].append(
            f'          <li><a href="https://www.goodreads.com/book/show/{book_id}" target="_blank" rel="noopener">{title}</a> by {author}</li>'
        )

    lines = []
    for category, entries in sections.items():
        if entries:
            lines.extend([
                '      <section class="quote-section">',
                f'        <h2 class="quote-section__title">{escape(category)}</h2>',
                '        <ul class="investments__list">',
                *entries,
                '        </ul>',
                '      </section>',
            ])
    published = sum(map(len, sections.values()))
    print(f"Found {published} of {len(books)} Goodreads books to publish")
    if skipped:
        print(f"Skipped {len(skipped)} unverified: {', '.join(skipped)}")
    return "\n".join(lines), published


def split_page(page):
    before, rest = page.split(START, 1)
    block, after = rest.split(END, 1)
    return before, block.strip("\n"), after


def count_books(block):
    return block.count("<li>")


def write_book_list(block):
    before, _, after = split_page(PAGE.read_text(encoding="utf-8"))
    PAGE.write_text("\n".join([before + START, block, END + after]), encoding="utf-8")


def live_book_list():
    try:
        return split_page(fetch(LIVE_PAGE))[1]
    except Exception as error:
        print(f"Could not read the live reading list: {error}")
        return None


def warn(message):
    print(f"::warning title=Goodreads refresh::{message}")


def refresh():
    _, saved, _ = split_page(PAGE.read_text(encoding="utf-8"))
    live = live_book_list()
    current, source = (live, "currently on robelm.com") if live else (saved, "saved in the repository")
    try:
        block, published = build_book_list()
        if published < count_books(current) * (1 - MAX_DROP):
            raise ValueError(f"Goodreads gave {published} books but {count_books(current)} are {source}")
    except Exception as error:
        write_book_list(current)
        warn(f"{error}. Kept the {count_books(current)} books {source}.")
        return False
    write_book_list(block)
    print(f"Published {published} Goodreads books")
    return True


if __name__ == "__main__":
    refresh()
