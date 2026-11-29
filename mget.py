#!/usr/bin/env python3

"""
mget - a small mirror downloader that combines the two wget behaviours you want:

  * wget1 style : recursive (-r), resumable/continue (-c), directory prefix (-P)
  * wget2 style : parallel downloads (--max-threads)

...plus disk-space guardrails so parallel downloads can never leave the whole
partition 100% full with every file truncated:

  * up-front preflight report: total bytes still to fetch vs. free space
  * configurable floor: --reserve SIZE and/or --min-free-pct PCT
  * low-space warnings: --warn-free-pct PCT
  * interactive "this file won't fit, continue?" before an oversized file
  * clean pause: active downloads are closed and kept as resumable .part files,
    so simply re-running the same command continues exactly where it stopped
    (the same trick you used with wget1, just automated).

Only the Python standard library is required (python3 >= 3.7).
"""

import argparse
import os
import re
import sys
import ssl
import time
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, unquote
from urllib.request import Request, build_opener, HTTPSHandler


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

_UNITS = {
    "": 1, "b": 1,
    "k": 1024, "kb": 1024,
    "m": 1024 ** 2, "mb": 1024 ** 2,
    "g": 1024 ** 3, "gb": 1024 ** 3,
    "t": 1024 ** 4, "tb": 1024 ** 4,
}


def parse_size(text):
    """Parse a human size like 512M or 1.5G into bytes."""
    s = str(text).strip().lower()
    m = re.match(r"^([0-9]*\.?[0-9]+)\s*([a-z]*)$", s)
    if not m:
        raise argparse.ArgumentTypeError("invalid size: %r" % text)
    unit = m.group(2)
    if unit not in _UNITS:
        raise argparse.ArgumentTypeError("invalid size unit: %r" % text)
    return int(float(m.group(1)) * _UNITS[unit])


def human(n):
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            if unit == "B":
                return "%d%s" % (int(n), unit)
            return "%.1f%s" % (n, unit)
        n /= 1024
    return "%.1fPiB" % n


def disk_usage(path):
    """Return (total_bytes, free_bytes_available) for the filesystem holding path."""
    p = os.path.abspath(path or ".")
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    st = os.statvfs(p or ".")
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize  # available to unprivileged users
    return total, free


def is_http(url):
    scheme = urlsplit(url).scheme.lower()
    return scheme in ("http", "https")


def norm_url(base, href):
    """Resolve href against base and normalise; return None if not an http(s) URL."""
    href = (href or "").strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    absu = urljoin(base, href)
    parts = urlsplit(absu)
    if parts.scheme.lower() not in ("http", "https"):
        return None
    # drop fragment, keep query
    return parts._replace(fragment="").geturl()


# extensions we consider "resources" rather than pages to crawl
BINARY_EXT = {
    "iso", "img", "dmg", "zip", "tar", "gz", "tgz", "bz2", "xz", "zst", "7z",
    "rar", "deb", "rpm", "apk", "exe", "msi", "pkg", "bin", "pdf", "doc",
    "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "epub", "mobi",
    "mp3", "flac", "ogg", "oga", "wav", "m4a", "aac", "mp4", "mkv", "avi",
    "mov", "webm", "flv", "wmv", "m4v", "jpg", "jpeg", "png", "gif", "webp",
    "bmp", "tiff", "ico", "svg", "css", "js", "mjs", "json", "xml", "txt",
    "csv", "woff", "woff2", "ttf", "otf", "eot", "map", "wasm", "rss", "atom",
}
HTML_EXT = {"html", "htm", "xhtml", "php", "asp", "aspx", "jsp", "shtml", "cgi"}


def url_ext(url):
    path = urlsplit(url).path
    seg = path.rsplit("/", 1)[-1]
    if "." not in seg:
        return ""
    return seg.rsplit(".", 1)[-1].lower()


def looks_like_page(url):
    ext = url_ext(url)
    if ext in BINARY_EXT:
        return False
    if ext in HTML_EXT or ext == "":
        return True
    # unknown extension -> crawl it, we'll inspect the content type
    return True


# --------------------------------------------------------------------------- #
# HTML / CSS link extraction
# --------------------------------------------------------------------------- #

# tag -> attribute holding a URL; value True means "page link", False = resource
TAG_ATTRS = {
    "a": [("href", True)],
    "area": [("href", True)],
    "img": [("src", False), ("data-src", False)],
    "script": [("src", False)],
    "link": [("href", False)],
    "source": [("src", False), ("srcset", "srcset")],
    "video": [("src", False), ("poster", False)],
    "audio": [("src", False)],
    "iframe": [("src", False)],
    "embed": [("src", False)],
    "object": [("data", False)],
    "input": [("src", False)],
}


class LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pages = []
        self.resources = []

    def _handle(self, tag, attrs):
        table = TAG_ATTRS.get(tag)
        if not table:
            return
        d = dict(attrs)
        for attr, kind in table:
            val = d.get(attr)
            if not val:
                continue
            if kind == "srcset":
                for part in val.split(","):
                    cand = part.strip().split(" ")[0].strip()
                    if cand:
                        self.resources.append(cand)
            elif kind is True:
                self.pages.append(val)
            else:
                self.resources.append(val)

    def handle_starttag(self, tag, attrs):
        self._handle(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        self._handle(tag, attrs)


CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", re.I)
CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\()?\s*(['"])([^'"]+)\1""", re.I)


def css_links(text):
    for m in CSS_URL_RE.finditer(text):
        yield m.group(2)
    for m in CSS_IMPORT_RE.finditer(text):
        yield m.group(2)


# --------------------------------------------------------------------------- #
# downloader
# --------------------------------------------------------------------------- #

class Item:
    __slots__ = ("url", "path", "size", "kind")

    def __init__(self, url, path, size=None, kind="resource"):
        self.url = url
        self.path = path
        self.size = size
        self.kind = kind


class Mget:
    def __init__(self, opts):
        self.o = opts
        self.prefix = os.path.abspath(opts.dir_prefix)
        self.timeout = opts.timeout
        self.ua = opts.user_agent
        self.reserve = opts.reserve
        self.min_free_pct = opts.min_free_pct
        self.warn_free_pct = opts.warn_free_pct
        self.low_space = threading.Event()
        self.lock = threading.Lock()
        self.seen = set()
        self.resources = []          # list of Item pending parallel download
        self.new_resources = []      # resources discovered while downloading (e.g. CSS)
        self.base_host = ""
        self.base_dir = "/"
        self.inflight = {}           # url -> remaining bytes (estimated)
        self.results = {"ok": [], "exists": [], "skip": [], "pause": [], "fail": []}
        self.warned_low = False
        ctx = ssl.create_default_context()
        if opts.no_check_certificate:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        self.opener = build_opener(HTTPSHandler(context=ctx))

    # ---- disk helpers ---------------------------------------------------- #

    def disk(self):
        return disk_usage(self.prefix)

    def required_free(self):
        total, _ = self.disk()
        return max(self.reserve, int(total * self.min_free_pct / 100.0))

    def free(self):
        _, free = self.disk()
        return free

    def note_space(self):
        total, free = self.disk()
        pct = 100.0 * free / total if total else 0
        if pct < self.warn_free_pct and not self.warned_low:
            self.warned_low = True
            self.log("! low disk space: %s free (%.1f%%) on the target partition"
                     % (human(free), pct))
        return total, free

    # ---- logging --------------------------------------------------------- #

    def log(self, msg, level=0):
        if level == 1 and self.o.quiet:
            return
        if level == 2 and not self.o.verbose:
            return
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()

    # ---- http ------------------------------------------------------------ #

    def req(self, url, headers=None, method=None):
        h = {"User-Agent": self.ua}
        if headers:
            h.update(headers)
        return Request(url, headers=h, method=method)

    def probe_length(self, url):
        """Return the total remote size in bytes, or None if unknown."""
        try:
            with self.opener.open(self.req(url, method="HEAD"), timeout=self.timeout) as r:
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit():
                    return int(cl)
        except Exception:
            pass
        try:
            with self.opener.open(self.req(url, {"Range": "bytes=0-0"}), timeout=self.timeout) as r:
                cr = r.headers.get("Content-Range")  # bytes 0-0/12345
                if cr and "/" in cr:
                    tot = cr.rsplit("/", 1)[-1]
                    if tot.isdigit():
                        return int(tot)
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit() and r.status == 200:
                    return int(cl)
        except Exception:
            pass
        return None

    # ---- url -> local path ---------------------------------------------- #

    def _safe(self, seg):
        seg = unquote(seg)
        seg = re.sub(r"[^A-Za-z0-9._@+~-]", "_", seg)
        return seg or "_"

    def url_to_path(self, url):
        parts = urlsplit(url)
        path = parts.path
        if path.endswith("/") or path == "":
            path += "index.html"
        segs = [s for s in path.split("/") if s not in ("", ".")]
        safe = [self._safe(s) for s in segs if s != ".."]
        if parts.query:
            q = re.sub(r"[^A-Za-z0-9._-]", "_", parts.query)[:80]
            if safe:
                safe[-1] = safe[-1] + "__" + q
            else:
                safe = ["index__" + q]
        if not safe:
            safe = ["index.html"]
        if len(safe[-1]) > 200:
            safe[-1] = safe[-1][:200]
        base = self.prefix
        if self.o.host_dirs:
            base = os.path.join(base, self._safe(parts.netloc))
        return os.path.join(base, *safe)

    # ---- crawl phase ----------------------------------------------------- #

    def crawl(self, start_url):
        """Discover pages (download them) and collect resources for parallel fetch."""
        if not looks_like_page(start_url):
            self.resources.append(Item(start_url, self.url_to_path(start_url)))
            self.seen.add(start_url)
            return

        base_host = urlsplit(start_url).netloc
        base_dir = urlsplit(start_url).path.rsplit("/", 1)[0]
        self.base_host, self.base_dir = base_host, base_dir
        frontier = [(start_url, 0)]
        self.seen.add(start_url)
        while frontier:
            url, depth = frontier.pop(0)
            target = self.url_to_path(url)
            data, headers, final = self.fetch_page(url, target)
            if data is None:
                continue
            ct = headers.get("Content-Type", "").lower()
            is_css = "css" in ct or url_ext(url) == "css"
            is_html = "html" in ct or url_ext(url) in HTML_EXT or (
                not ct and looks_like_page(url))

            if is_css:
                text = data.decode("utf-8", "replace")
                for link in css_links(text):
                    u = norm_url(url, link)
                    if u and u not in self.seen and self.same_scope(u, base_host, base_dir):
                        self.seen.add(u)
                        self.resources.append(Item(u, self.url_to_path(u)))
                continue
            if not is_html:
                continue

            text = data.decode("utf-8", "replace")
            parser = LinkExtractor()
            try:
                parser.feed(text)
            except Exception:
                pass
            for link in parser.resources:
                u = norm_url(url, link)
                if u and u not in self.seen and self.same_scope(u, base_host, base_dir):
                    self.seen.add(u)
                    self.resources.append(Item(u, self.url_to_path(u)))
            if depth >= self.o.level:
                continue
            for link in parser.pages:
                u = norm_url(url, link)
                if not u or u in self.seen or not self.same_scope(u, base_host, base_dir):
                    continue
                self.seen.add(u)
                if looks_like_page(u):
                    frontier.append((u, depth + 1))
                else:
                    self.resources.append(Item(u, self.url_to_path(u)))

    def enqueue_discovered(self, url):
        if not url or url in self.seen:
            return
        if not self.same_scope(url, self.base_host, self.base_dir):
            return
        self.seen.add(url)
        with self.lock:
            self.new_resources.append(Item(url, self.url_to_path(url)))

    def discover_from_css(self, item, path):
        if url_ext(item.url) != "css" and url_ext(path) != "css":
            return
        try:
            with open(path, "r", errors="replace") as f:
                text = f.read()
        except OSError:
            return
        for link in css_links(text):
            self.enqueue_discovered(norm_url(item.url, link))

    def same_scope(self, url, host, base_dir):
        parts = urlsplit(url)
        if not self.o.span_hosts and parts.netloc != host:
            return False
        if self.o.no_parent:
            d = parts.path.rsplit("/", 1)[0]
            if not d.startswith(base_dir if base_dir else "/"):
                return False
        return True

    def fetch_page(self, url, target):
        """GET a page, save it to disk, return (bytes, headers, final_url) or (None,...)."""
        if self.low_space.is_set():
            return None, {}, url
        total, free = self.note_space()
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        last_err = None
        for attempt in range(self.o.retries + 1):
            try:
                with self.opener.open(self.req(url), timeout=self.timeout) as r:
                    data = r.read()
                    headers = dict(r.headers)
                    final = r.geturl()
                with open(target, "wb") as f:
                    f.write(data)
                self.log("[page] %s (%s)" % (url, human(len(data))), 2)
                return data, headers, final
            except (HTTPError, URLError, OSError) as e:
                last_err = e
                if isinstance(e, HTTPError) and e.code in (404, 403, 410):
                    break
                time.sleep(0.5 * (attempt + 1))
        self.log("[fail] %s: %s" % (url, last_err), 1)
        return None, {}, url

    # ---- preflight ------------------------------------------------------- #

    def preflight(self):
        self.log("Probing %d file(s) for size..." % len(self.resources), 2)
        with ThreadPoolExecutor(max_workers=min(self.o.max_threads * 2, 16)) as ex:
            sizes = list(ex.map(self.probe_length, [it.url for it in self.resources]))
        for it, sz in zip(self.resources, sizes):
            it.size = sz

        known = [it for it in self.resources if it.size is not None]
        unknown = [it for it in self.resources if it.size is None]
        total_need = 0
        for it in known:
            total_need += max(0, it.size - self.local_offset(it))

        total, free = self.disk()
        floor = self.required_free()
        self.log("")
        self.log("Disk preflight on %s" % self.prefix)
        self.log("  partition        : %s total, %s free (%.1f%% free)"
                 % (human(total), human(free), 100.0 * free / total if total else 0))
        self.log("  keep free        : %s (reserve %s / %d%% of partition)"
                 % (human(floor), human(self.reserve), self.min_free_pct))
        self.log("  to fetch (known) : %s across %d file(s)%s"
                 % (human(total_need), len(known),
                    "" if not unknown else "  (+%d unknown size)" % len(unknown)))
        usable = free - floor
        if total_need <= usable:
            self.log("  verdict          : fits (about %s will remain free)"
                     % human(usable - total_need))
        else:
            self.log("  verdict          : WILL NOT FIT -- need %s more than available"
                     % human(total_need - usable))
            # walk the queue in order and show where space runs out
            cum = 0
            for idx, it in enumerate(known, 1):
                if it.size is None:
                    continue
                cum += max(0, it.size - self.local_offset(it))
                if cum > usable:
                    self.log("                     space runs out around file #%d: %s"
                             % (idx, it.url))
                    break
        self.log("")

    # ---- resume helpers -------------------------------------------------- #

    def local_offset(self, item):
        part = item.path + ".part"
        if os.path.exists(part):
            return os.path.getsize(part)
        if self.o.resume and os.path.exists(item.path):
            return os.path.getsize(item.path)
        return 0

    def resolve_local(self, target):
        """Return (mode, workfile, offset): mode in {'exists','part','new'}."""
        part = target + ".part"
        if os.path.exists(part):
            return "part", part, os.path.getsize(part)
        if os.path.exists(target):
            if self.o.resume:
                return "part", target, os.path.getsize(target)
            return "exists", target, 0
        return "new", part, 0

    def reserved_bytes(self, exclude=None):
        with self.lock:
            return sum(v for k, v in self.inflight.items() if k != exclude)

    def set_inflight(self, url, remaining):
        with self.lock:
            self.inflight[url] = max(0, remaining)

    def clear_inflight(self, url):
        with self.lock:
            self.inflight.pop(url, None)

    # ---- the actual download -------------------------------------------- #

    def download_one(self, item):
        url, target = item.url, item.path
        try:
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        except OSError as e:
            return self._record("fail", item, str(e))

        mode, workfile, offset = self.resolve_local(target)
        if mode == "exists":
            return self._record("exists", item, "already present")

        last_err = None
        for attempt in range(self.o.retries + 1):
            if self.low_space.is_set():
                return self._record("pause", item, "paused: low disk space")
            try:
                return self._attempt(item, workfile, offset)
            except _Paused as p:
                self.low_space.set()
                return self._record("pause", item, str(p))
            except (HTTPError, URLError, OSError, TimeoutError) as e:
                last_err = e
                # refresh offset, keep whatever was written (resumable)
                if os.path.exists(workfile):
                    offset = os.path.getsize(workfile)
                else:
                    offset = 0
                time.sleep(0.5 * (attempt + 1))
        return self._record("fail", item, str(last_err))

    def _attempt(self, item, workfile, offset):
        url, target = item.url, item.path
        headers = {"Range": "bytes=%d-" % offset} if offset > 0 else {}
        try:
            resp = self.opener.open(self.req(url, headers), timeout=self.timeout)
        except HTTPError as e:
            if e.code == 416 and offset > 0:
                # range not satisfiable -> restart clean
                offset = 0
                workfile = target + ".part"
                resp = self.opener.open(self.req(url), timeout=self.timeout)
            else:
                raise

        with resp:
            status = resp.status
            total = item.size
            cr = resp.headers.get("Content-Range")
            if cr and "/" in cr:
                tot = cr.rsplit("/", 1)[-1]
                if tot.isdigit():
                    total = int(tot)
            cl = resp.headers.get("Content-Length")
            if total is None and cl and cl.isdigit() and status == 200:
                total = int(cl)

            if offset > 0 and status == 206:
                f = open(workfile, "ab")
                have = offset
            else:
                f = open(workfile, "wb")
                have = 0

            self.set_inflight(url, (total - have) if total else 0)
            floor = self.required_free()
            paused = False
            try:
                last_check = 0.0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    try:
                        f.write(chunk)
                    except OSError as e:
                        raise _Paused("write failed (disk full?): %s" % e)
                    have += len(chunk)
                    if total:
                        self.set_inflight(url, max(0, total - have))
                    now = time.time()
                    if now - last_check > 0.5:
                        last_check = now
                        free = self.free()
                        if free < floor:
                            paused = True
                            break
                        self.note_space()
            finally:
                f.close()
                self.clear_inflight(url)

            if paused:
                raise _Paused("free space fell below %s" % human(floor))

        if total is not None and have < total:
            raise URLError("short read: %d of %d bytes" % (have, total))
        if workfile != target:
            os.replace(workfile, target)
        self.discover_from_css(item, target)
        return self._record("ok", item, human(have), size=have)

    # ---- results --------------------------------------------------------- #

    def _record(self, kind, item, msg, size=None):
        with self.lock:
            self.results[kind].append((item, msg))
        tag = {"ok": "ok   ", "exists": "have ", "skip": "skip ",
               "pause": "pause", "fail": "FAIL "}[kind]
        lvl = 2 if kind in ("ok", "exists") else 0
        self.log("[%s] %s%s" % (tag, item.url, (" -- " + msg) if msg else ""), lvl)
        return kind

    # ---- scheduler ------------------------------------------------------- #

    def ask_fit(self, item, need, avail):
        too_big = item.size is not None and need > (self.disk()[0] - self.required_free())
        desc = ("%s needs %s but only %s is usable now"
                % (item.url, human(need), human(avail)))
        if too_big:
            desc += " (larger than the whole usable partition)"
        if self.o.assume == "yes":
            self.log("! " + desc + " -- continuing (--assume yes)")
            return True
        if self.o.assume == "no" or not sys.stdin.isatty():
            self.log("! " + desc + " -- skipping (non-interactive)")
            return False
        try:
            ans = input("%s\n  It won't fit. Continue anyway? [y/N] " % desc)
        except EOFError:
            return False
        return ans.strip().lower() in ("y", "yes")

    def run(self, urls, dry_run=False):
        self.log("Crawling (level=%s)... " % (self.o.level or "inf"), 1)
        for u in urls:
            self.crawl(u)
        self.log("Discovered %d resource(s)." % len(self.resources), 1)

        if not dry_run:
            self.preflight()
        else:
            self.preflight()

        if dry_run:
            self.log("(dry-run: nothing downloaded)")
            return 0

        floor = self.required_free()
        pending = list(self.resources)
        done_urls = set(self.seen)
        stop = False

        with ThreadPoolExecutor(max_workers=max(1, self.o.max_threads)) as ex:
            futures = {}
            while (pending or futures) and not stop:
                while pending and len(futures) < self.o.max_threads and not stop:
                    item = pending.pop(0)
                    free = self.free()
                    if free < floor:
                        self.low_space.set()
                        stop = True
                        pending.insert(0, item)
                        break
                    need = None
                    if item.size is None:
                        item.size = self.probe_length(item.url)
                    if item.size is not None:
                        need = max(0, item.size - self.local_offset(item))
                    avail = free - floor - self.reserved_bytes()
                    if need is not None and need > avail:
                        if not self.ask_fit(item, need, avail):
                            self._record("skip", item, "won't fit (%s > %s)"
                                         % (human(need), human(avail)))
                            continue
                    fut = ex.submit(self.download_one, item)
                    futures[fut] = item
                if not futures:
                    break
                finished, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for f in finished:
                    futures.pop(f, None)
                    try:
                        f.result()
                    except Exception as e:
                        self.log("[FAIL] unexpected: %s" % e, 0)
                with self.lock:
                    if self.new_resources:
                        pending.extend(self.new_resources)
                        self.new_resources = []
                if self.low_space.is_set():
                    stop = True
            # drain remaining in-flight (they will pause cleanly and keep .part)
            for f in futures:
                try:
                    f.result()
                except Exception:
                    pass

        self.summary(stop)
        if stop:
            return 3
        if self.results["fail"]:
            return 4
        return 0

    def summary(self, stopped):
        r = self.results
        self.log("")
        self.log("Summary: %d saved, %d already present, %d skipped, %d paused, %d failed"
                 % (len(r["ok"]), len(r["exists"]), len(r["skip"]),
                    len(r["pause"]), len(r["fail"])))
        total, free = self.disk()
        self.log("Free space now: %s of %s (%.1f%%)"
                 % (human(free), human(total), 100.0 * free / total if total else 0))
        paused_or_left = r["pause"]
        if stopped or paused_or_left:
            self.log("")
            self.log("Stopped early to protect the disk. Completed files are kept, and")
            self.log("incomplete ones are stored as resumable '.part' files.")
            self.log("Free some space (or move finished files elsewhere) and simply")
            self.log("re-run the same command to continue exactly where it stopped.")
        if r["skip"]:
            self.log("")
            self.log("Skipped (won't fit, re-run after freeing space):")
            for item, _ in r["skip"]:
                self.log("  %s" % item.url)


class _Paused(Exception):
    pass


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #

def build_parser():
    p = argparse.ArgumentParser(
        prog="mget",
        description="Recursive, resumable, parallel downloader with disk-space guardrails.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
               "  mget -r -P /backup https://example.com/files/\n"
               "  mget -r -c --max-threads 8 --reserve 2G https://example.com/\n"
               "  mget -r --min-free-pct 5 https://example.com/iso/\n")
    p.add_argument("urls", nargs="+", help="starting URL(s)")
    p.add_argument("-r", "--recursive", action="store_true",
                   help="recurse into links (wget1 -r)")
    p.add_argument("-l", "--level", type=int, default=5,
                   help="maximum recursion depth (0 = unlimited; default 5)")
    p.add_argument("-np", "--no-parent", action="store_true",
                   help="do not ascend above the start directory")
    p.add_argument("-H", "--span-hosts", action="store_true",
                   help="allow descending into other hosts")
    p.add_argument("-P", "--directory-prefix", dest="dir_prefix", default=".",
                   help="where to save files (default: current directory)")
    p.add_argument("--no-host-directories", dest="host_dirs", action="store_false",
                   help="do not create a directory per host")
    p.add_argument("-j", "--max-threads", type=int, default=5,
                   help="parallel downloads (default 5; wget2 style)")
    p.add_argument("-c", "--continue", dest="resume", action="store_true",
                   help="treat existing target files as partials and resume them")
    p.add_argument("--reserve", type=parse_size, default=parse_size("0"),
                   help="always keep at least this much free (e.g. 2G)")
    p.add_argument("--min-free-pct", type=float, default=5.0,
                   help="stop/pause when free space drops below this %% (default 5)")
    p.add_argument("--warn-free-pct", type=float, default=10.0,
                   help="warn when free space drops below this %% (default 10)")
    p.add_argument("--assume", choices=("ask", "yes", "no"), default="ask",
                   help="answer for the 'won't fit' prompt (default ask)")
    p.add_argument("--retries", type=int, default=3, help="network retries (default 3)")
    p.add_argument("--timeout", type=float, default=30.0, help="socket timeout seconds")
    p.add_argument("-k", "--no-check-certificate", action="store_true",
                   help="do not validate TLS certificates")
    p.add_argument("--user-agent", default="mget/1.0", help="User-Agent header")
    p.add_argument("--dry-run", action="store_true",
                   help="crawl + preflight report only, download nothing")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("-q", "--quiet", action="store_true")
    return p


def main(argv=None):
    opts = build_parser().parse_args(argv)
    if not opts.recursive:
        # single URL mode: still works, just no crawling (like wget without -r)
        opts.level = 0
    if opts.level < 0:
        opts.level = 0
    m = Mget(opts)
    try:
        return m.run(opts.urls, dry_run=opts.dry_run)
    except KeyboardInterrupt:
        sys.stderr.write("\nInterrupted. Partial files (.part) are kept and resumable.\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
