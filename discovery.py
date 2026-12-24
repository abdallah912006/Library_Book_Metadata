"""Immutable snapshots, integrity verification, and controlled online acquisition."""
import csv
import hashlib
import json
import logging
import os
import re
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests

from isbn_utils import isbn13
from text_processing import readings

COLUMNS = ["file", "source_url", "retrieved_at_utc", "sha256", "rows", "notes"]
DOTENV_PATH = Path(__file__).resolve().parents[1] / ".env"
SECRET_QUERY = {"key", "api_key", "apikey", "token", "access_token", "password", "authorization"}


def digest(content):
    return hashlib.sha256(content).hexdigest()


def public_url(url):
    parts = urlsplit(url)
    if parts.username or parts.password or any(name.casefold() in SECRET_QUERY
                                               for name, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise RuntimeError("Credential-bearing URLs cannot be requested or recorded")
    return url


def json_object(content, kind):
    try:
        payload = json.loads(content)
    except (ValueError, UnicodeError):
        raise RuntimeError(f"{kind} returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise RuntimeError(f"{kind} returned a non-object JSON payload")
    return payload


def object_list(payload, field, kind, required=False):
    values = payload.get(field, None if required else [])
    if not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
        raise RuntimeError(f"{kind} returned an invalid {field} collection")
    return values


def volume_items(payload):
    items = object_list(payload, "items", "google")
    count = payload.get("totalItems", len(items))
    if type(count) is not int or count < 0 or any(not isinstance(item.get("volumeInfo"), dict) for item in items):
        raise RuntimeError("google returned invalid volume metadata")
    for item in items:
        book = item["volumeInfo"]
        for field in ("authors", "categories"):
            string_list(book, field, "google")
        object_list(book, "industryIdentifiers", "google")
        if any(book.get(field) is not None and not isinstance(book[field], str)
               for field in ("title", "subtitle", "publishedDate", "description", "language", "publisher")):
            raise RuntimeError("google returned malformed bibliographic text")
        if any(item.get(field) is not None and not isinstance(item[field], dict) for field in ("accessInfo", "saleInfo")):
            raise RuntimeError("google returned invalid digital access metadata")
    return items, count


def string_list(payload, field, kind):
    values = payload.get(field, [])
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise RuntimeError(f"{kind} returned an invalid {field} collection")
    return values


def search_works(blob):
    works = object_list(json_object(blob, "ol_search"), "docs", "ol_search", required=True)
    for work in works:
        editions = work.get("editions", {})
        if not isinstance(editions, dict):
            raise RuntimeError("ol_search returned invalid nested editions")
        object_list(editions, "docs", "ol_search")
        for field in ("subject", "author_name"):
            string_list(work, field, "ol_search")
    return works


def edition_object(blob, expected):
    book = json_object(blob, "ol_edition")
    if book.get("key") != expected:
        raise RuntimeError("ol_edition returned a different edition identifier")
    for field in ("isbn_10", "isbn_13", "subjects", "publishers", "contributions"):
        string_list(book, field, "ol_edition")
    object_list(book, "authors", "ol_edition")
    object_list(book, "languages", "ol_edition")
    if any(book.get(field) is not None and not isinstance(book[field], str)
           for field in ("title", "subtitle", "publish_date", "by_statement", "pagination", "edition_name")):
        raise RuntimeError("ol_edition returned malformed bibliographic text")
    return book


def author_object(blob, expected):
    author = json_object(blob, "author")
    if author.get("key") != expected or not isinstance(author.get("name"), str) or not author["name"].strip():
        raise RuntimeError("author returned invalid identity metadata")
    return author


class Snapshots:
    def __init__(self, root):
        self.root = Path(root)
        self.manifest = self.root / "MANIFEST.csv"
        self.rows = []
        if self.manifest.exists():
            with self.manifest.open(encoding="utf-8", newline="") as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != COLUMNS:
                    raise ValueError("Unexpected raw manifest schema")
                self.rows = list(reader)
        if len({r["file"] for r in self.rows}) != len(self.rows):
            raise ValueError("Duplicate manifest file")

    def read(self, row):
        path = self.root / row["file"]
        if path.parent.resolve() != self.root.resolve() or not path.is_file():
            raise ValueError(f"Missing or invalid raw path: {row['file']}")
        content = path.read_bytes()
        if digest(content) != row["sha256"]:
            raise ValueError(f"Raw hash mismatch: {path.name}")
        return content

    def verify(self):
        if not self.rows:
            raise ValueError("The raw manifest has no snapshots")
        for row in self.rows:
            self.read(row)

    def find(self, url, kind):
        return next((r for r in self.rows if r["source_url"] == url and
                     r["notes"].split(":", 1)[0] == kind), None)

    def save(self, url, content, kind, notes, rows, suffix):
        public_url(url)
        now = datetime.now(timezone.utc)
        name = f"{now:%Y%m%dT%H%M%S%fZ}_{kind}_{digest(url.encode())[:12]}.{suffix}"
        row = dict(file=name, source_url=url, retrieved_at_utc=now.isoformat(),
                   sha256=digest(content), rows=rows, notes=f"{kind}:{notes}")
        return self.store_row(row, content)

    def store_row(self, row, content):
        public_url(row["source_url"])
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / row["file"]).open("xb") as stream:
            stream.write(content)
        scratch = self.manifest.with_suffix(".tmp")
        with scratch.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows([*self.rows, row])
        scratch.replace(self.manifest)
        self.rows.append(row)
        return row


def setting_with_source(name):
    if DOTENV_PATH.is_file():
        for line in DOTENV_PATH.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip().removeprefix("export ").strip() == name:
                value = value.strip().strip('"').strip("'").strip()
                if value:
                    return value, DOTENV_PATH.name
                break
    value = os.getenv(name, "").strip()
    return value, "process environment" if value else "unset"


def local_setting(name):
    return setting_with_source(name)[0]


def google_error(response, key):
    try:
        error = response.json().get("error", {})
    except (ValueError, AttributeError):
        return "", False
    if not isinstance(error, dict):
        return "", False
    details = error.get("details", [])
    info = next((item for item in details if isinstance(item, dict) and
                 str(item.get("@type", "")).endswith("/google.rpc.ErrorInfo")), {}) if isinstance(details, list) else {}
    metadata = info.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    allowed = ("consumer", "service", "quota_metric", "quota_limit", "quota_limit_value",
               "quota_unit", "quota_location", "window_start_time")
    fields = {"status": error.get("status"), "reason": info.get("reason"),
              **{name: metadata.get(name) for name in allowed}}
    safe = {name: value for name, value in fields.items() if isinstance(value, str)
            and re.fullmatch(r"[A-Za-z0-9_./:{}-]{1,160}", value) and key not in value}
    daily_quota = response.status_code == 429 and (
        metadata.get("quota_limit") == "defaultPerDayPerProject"
        or str(metadata.get("quota_unit", "")).startswith("1/d/")
    )
    return ", ".join(f"{name}={value}" for name, value in safe.items()), daily_quota


class Collector:
    def __init__(self, config, store, shared_cache=None):
        self.config = config
        self.store = store
        self.shared_cache = shared_cache
        self.session = requests.Session()
        self.agent = config["user_agent"]
        self.contact = local_setting("LIBRARY_CONTACT_EMAIL")
        self.last = 0
        self.delay = max(1, config["delay"])
        self.used_files = set()
        self.robots = None
        self.stats = dict(cache_hits=0, cache_misses=0, author_api_requests=0,
                          requests_saved=0)

    def request(self, url, headers, kind, params=None):
        public_url(url)
        origin = urlsplit(url).netloc
        target = url
        for _ in range(6):
            public_url(target)
            destination = urlsplit(target)
            if destination.scheme != "https" or destination.netloc != origin:
                raise RuntimeError(f"{kind} redirected outside its configured HTTPS origin: {url}")
            if kind == "mit" and self.robots and not self.robots.can_fetch(self.agent, target):
                raise RuntimeError(f"OCW robots.txt disallows the request or its redirect: {url}")
            time.sleep(max(0, self.delay - (time.monotonic() - self.last)))
            self.last = time.monotonic()
            if kind == "author":
                self.stats["author_api_requests"] += 1
            response = self.session.get(target, headers=headers, timeout=self.config["timeout"],
                                        allow_redirects=False, params=params)
            if not response.is_redirect:
                return response
            if params and kind == "google":
                # The authenticated endpoint is canonical. Avoid forwarding
                # query credentials or accepting credential-bearing redirects.
                raise RuntimeError("Google Books returned an unexpected redirect")
            location = response.headers.get("Location")
            if not location:
                raise RuntimeError(f"{kind} returned a redirect without a destination")
            target = urljoin(target, location)
        raise RuntimeError(f"{kind} exceeded redirect limit: {url}")

    def download(self, url, kind):
        public_url(url)
        headers = {"User-Agent": self.agent + (f" ({self.contact})" if self.contact else "")}
        configured_key = local_setting("GOOGLE_BOOKS_API_KEY")
        if configured_key and configured_key in unquote(url):
            raise RuntimeError("Credential-bearing URLs cannot be requested or recorded")
        key = ""
        if kind == "google":
            key = configured_key
            if not key:
                raise RuntimeError("Set GOOGLE_BOOKS_API_KEY to query public Google Books metadata")
            endpoint = urlsplit(url)
            if endpoint.scheme != "https" or endpoint.netloc != "www.googleapis.com" or endpoint.path != "/books/v1/volumes":
                raise RuntimeError("Google Books credentials require the official HTTPS volumes endpoint")
        for attempt in range(self.config["retries"] + 1):
            try:
                response = self.request(url, headers, kind, params={"key": key} if key else None)
            except requests.RequestException as error:
                failure = type(error).__name__
            else:
                if 200 <= response.status_code < 300:
                    if key and key.encode() in response.content:
                        raise RuntimeError("Google Books response contains credential material and cannot be cached")
                    if key:
                        try:
                            payload = response.json()
                        except ValueError:
                            raise RuntimeError("Google Books returned a non-JSON success response") from None
                        if not isinstance(payload, dict) or payload.get("kind") != "books#volumes":
                            raise RuntimeError("Google Books returned an unexpected success payload")
                    if configured_key and configured_key.encode() in response.content:
                        raise RuntimeError(f"{kind} response contains credential material and cannot be cached")
                    return response.content, url if key else public_url(response.url)
                failure = f"HTTP {response.status_code}"
                if key:
                    detail, daily_quota = google_error(response, key)
                    if detail:
                        failure += f"; {detail}"
                    if daily_quota:
                        break
                if response.status_code not in (429, 500, 502, 503, 504):
                    break
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = int(retry_after)
                elif retry_after:
                    try:
                        delay = max(0, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                    except (ValueError, TypeError):
                        delay = 0
                else:
                    delay = 0
                if attempt < self.config["retries"] and delay:
                    if delay > 60:
                        failure += f"; provider requests waiting {int(delay)} seconds before retry"
                        break
                    time.sleep(delay)
            if attempt < self.config["retries"]:
                time.sleep(2 ** attempt)
        raise RuntimeError(f"{kind} request failed ({failure}): {url}")

    def fetch(self, url, kind, counter, note=""):
        public_url(url)
        key = local_setting("GOOGLE_BOOKS_API_KEY")
        if key and key in unquote(url):
            raise RuntimeError("Credential-bearing URLs cannot be requested or recorded")
        row = self.store.find(url, kind)
        if row:
            self.used_files.add(row["file"])
            if kind == "author":
                self.stats["cache_hits"] += 1
                self.stats["requests_saved"] += 1
            return self.store.read(row), row
        shared = self.shared_cache.find(url, kind) if self.shared_cache else None
        if shared:
            content = self.shared_cache.read(shared)
            self.store.store_row(shared, content)
            self.used_files.add(shared["file"])
            if kind == "author":
                self.stats["cache_hits"] += 1
                self.stats["requests_saved"] += 1
            return content, shared
        if kind == "author":
            self.stats["cache_misses"] += 1
        if kind in {"mit", "robots"} and not self.contact:
            raise RuntimeError("Set LIBRARY_CONTACT_EMAIL for the OCW scraper User-Agent")
        content, final = self.download(url, kind)
        # Record the destination without its query string.
        destination = urlsplit(final)
        note += f"; destination={destination.netloc}{destination.path}"
        row = self.store.save(url, content, kind, note, counter(content),
                              "html" if kind == "mit" else "txt" if kind == "robots" else "json")
        self.used_files.add(row["file"])
        return content, row

    def mit(self, limit):
        base = self.config["mit"].rstrip("/")
        relevant_courses = list(self.config["courses"].items())
        raw, _ = self.fetch(base + "/robots.txt", "robots", lambda content: content.count(b"\n"))
        robots = RobotFileParser()
        robots.parse(raw.decode("utf-8").splitlines())
        self.robots = robots
        self.delay = max(self.delay, robots.crawl_delay(self.agent) or 1)
        result = []
        for slug, page in relevant_courses:
            url = f"{base}/courses/{slug}/pages/{page}/"
            if not robots.can_fetch(self.agent, url):
                raise RuntimeError(f"OCW robots.txt disallows {url}")
            counter = lambda content: len(readings(content, slug, url, ""))
            content, row = self.fetch(url, "mit", counter, slug)
            result.extend(readings(content, slug, url, row["file"]))
            if limit and len(result) >= limit:
                return result[:limit]
        return result

    def openlibrary(self, citation):
        base = self.config["openlibrary"].rstrip("/")
        fields = ("key,title,author_key,author_name,editions,editions.key,editions.title,"
                  "isbn,language,subject,availability,ebook_access")
        limit = self.bounded("openlibrary_page_size", 3, 100)
        pages = self.bounded("openlibrary_pages", 2, 20)
        per_work = self.bounded("openlibrary_editions_per_work", 2, 20)
        seen = {}

        def search(query):
            usable = False
            expected = query.get("q", "").removeprefix("isbn:")
            for page in range(1, pages + 1):
                params = {**query, "fields": fields, "limit": limit}
                if page > 1:
                    params["page"] = page
                url = base + "/search.json?" + urlencode(params)
                content, _ = self.fetch(url, "ol_search", lambda blob: len(search_works(blob)))
                works = search_works(content)
                for work in works:
                    editions = work.get("editions", {})
                    for entry in object_list(editions, "docs", "ol_search")[:per_work]:
                        key = entry.get("key")
                        if not isinstance(key, str) or not re.fullmatch(r"/books/OL\d+M", key):
                            continue
                        if key not in seen:
                            data, _ = self.fetch(base + key + ".json", "ol_edition",
                                                 lambda blob: int(bool(edition_object(blob, key))), str(work.get("key", "")))
                            seen[key] = edition_object(data, key)
                        edition = seen[key]
                        if not isinstance(edition.get("title"), str) or not edition["title"].strip():
                            continue
                        identifiers = [code for field in ("isbn_10", "isbn_13") for code in (edition.get(field) or [])]
                        usable |= not expected or any(isbn13(code) == expected for code in identifiers)
                        for entry in object_list(edition, "authors", "ol_edition"):
                            reference = entry.get("author")
                            author = entry.get("key") or (reference.get("key") if isinstance(reference, dict) else "")
                            if isinstance(author, str) and re.fullmatch(r"/authors/OL\d+A", author):
                                self.fetch(base + author + ".json", "author",
                                           lambda blob: int(bool(author_object(blob, author))))
                if len(works) < limit:
                    break
            return usable

        self.search_citation(citation, search, lambda title: {"title": title},
                             lambda code: {"q": "isbn:" + code})

    def google(self, citation):
        size = self.bounded("google_page_size", 10, 40)
        pages = self.bounded("google_pages", 2, 20)
        def search(query):
            usable = False
            expected = query.removeprefix("isbn:") if query.startswith("isbn:") else ""
            for page in range(pages):
                params = dict(q=query, maxResults=size, startIndex=page * size, printType="books")
                url = self.config["google"] + "?" + urlencode(params)
                def get_items(blob):
                    return volume_items(json_object(blob, "google"))
                content, _ = self.fetch(url, "google", lambda blob: len(get_items(blob)[0]))
                items, total = get_items(content)
                usable |= any(isinstance(item.get("id"), str) and
                              isinstance(item["volumeInfo"].get("title"), str)
                              and item["volumeInfo"]["title"].strip() != "" and (not expected or any(
                                  isbn13(identifier.get("identifier")) == expected
                                  for identifier in object_list(item["volumeInfo"], "industryIdentifiers", "google")
                              )) for item in items)
                if not items or (page + 1) * size >= total:
                    break
            return usable

        self.search_citation(citation, search, lambda title: f'intitle:"{title.replace(chr(34), "")}"',
                             lambda code: "isbn:" + code)

    def bounded(self, field, default, limit):
        value = self.config.get(field, default)
        if type(value) is not int or not 1 <= value <= limit:
            raise ValueError(f"{field} must be an integer from 1 to {limit}")
        return value

    def search_citation(self, citation, search, by_title, by_isbn):
        usable, errors = False, []
        for code in dict.fromkeys(citation["isbns"]):
            try:
                usable |= search(by_isbn(code))
            except RuntimeError as error:
                if "HTTP 429" in str(error) or "HTTP 403" in str(error) or "HTTP 401" in str(error):
                    raise
                errors.append(str(error))
        if not usable and citation["title"]:
            search(by_title(citation["title"]))
        if errors:
            raise RuntimeError(" | ".join(errors))

    def collect(self, source, citations):
        errors = []
        for citation in citations:
            if citation.get("citation_kind") == "draft" or (not citation["isbns"] and not citation["title"]):
                continue
            try:
                getattr(self, source)(citation)
            except RuntimeError as error:
                errors.append(str(error))
                logging.error("%s", error)
                if source == "google" and any(word in str(error) for word in ("429", "403", "401", "API_KEY")):
                    break
        return errors
