#!/usr/bin/env python3
"""Browse the exported wiki from a phone: a small on-demand Markdown server.

    python wiki_server.py                  # serve ./wiki on port 8765
    python wiki_server.py /vol/wiki -p 9000
    python wiki_server.py --host 127.0.0.1 # this machine only

Then open http://<this-mac>.local:8765 in Safari (Share -> Add to Home Screen
makes it feel like an app).  Away from home, reach it over Tailscale.

URLs mirror the export's file layout, so the relative links cme writes into
every page work without rewriting: a link to "../Team%20Pages.md" resolves in
the browser to the next page's URL exactly as it would on disk.  A page is
rendered when requested - there is no build step, so a fresh export shows up
on the next page load.

Search and child-page lists come from cme_index.py's index files (titles,
ordering, hierarchy, authors, dates).  They load in the background; a space
whose index file cannot be read falls back to index/pages.json and directory
listings.  /search filters by space, author and date range, and searches
either titles or page text.

Page-text search uses a SQLite FTS5 index kept OUTSIDE the wiki, on local
disk (default ~/Library/Caches/wiki-server/, or --search-db).  SQLite's
locking is not safe on network shares, and the first build reads every page
once, so it would be slow there too.  The index is built in the background
and kept in step with cme_index.py's output: after each export only changed
pages are re-read.  It stores no page text, only the search index (words and
positions), but that is still derived from company content, so the file is
created readable by you alone.  --no-fulltext turns it off.

Set WIKI_PASSWORD (environment or .env) to require HTTP Basic auth.  The
content is internal company material: on plain HTTP the password crosses the
network in the clear, so outside a trusted LAN use Tailscale, which encrypts.
"""
from __future__ import annotations

import argparse
import base64
import functools
import hashlib
import hmac
import html
import json
import mimetypes
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from email.utils import formatdate, parsedate_to_datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from markdown_it import MarkdownIt

HERE = Path(__file__).resolve().parent

# cme emits GFM tables and a little raw HTML (<mark>, <details>, ...).
MD = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])

PAGE_SIZE = 50                    # search results per page
INDEX_RECHECK_SECONDS = 60
CHUNK = 256 * 1024
FTS_SCHEMA = "1"                  # bump to force a full-text rebuild
FTS_READERS = 8                   # parallel file reads: SMB is latency-bound
FTS_BATCH = 200                   # pages per commit while indexing


# --------------------------------------------------------------------------
# index: titles, hierarchy, search
# --------------------------------------------------------------------------

@dataclass
class Entry:
    id: str
    title: str
    path: str                     # relative to the wiki root, "/"-separated
    space: str
    parent: Optional[str] = None
    children: List[str] = field(default_factory=list)
    position: float = 0
    updated: str = ""             # YYYY-MM-DD
    updated_by: str = ""
    created: str = ""             # YYYY-MM-DD
    created_by: str = ""
    url: str = ""
    labels: List[str] = field(default_factory=list)
    key: str = ""                 # folded title, for search
    author_keys: Tuple[str, ...] = ()   # folded creator and last editor
    stamp: str = ""               # changes whenever the page's file does


def fold(text: str) -> str:
    """Case- and accent-insensitive form for matching."""
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in text if not unicodedata.combining(c))


class WikiIndex:
    """In-memory view of cme_index.py's output, reloaded when it changes."""

    def __init__(self, root: Path):
        self.root = root
        self.manifest = root / "index.json"
        self.lock = threading.Lock()
        self.by_path: Dict[str, Entry] = {}
        self.by_id: Dict[str, Entry] = {}
        self.spaces: List[dict] = []
        self.loaded_mtime = 0.0
        self.loading = False
        self.error = ""
        self.unreadable: List[str] = []
        self.authors: Dict[str, List[str]] = {}   # space key ("" = all) -> names
        self.last_check = 0.0
        # called with the new by_id map after every (re)load
        self.on_loaded: Optional[Callable[[Dict[str, Entry]], None]] = None

    # -- loading ------------------------------------------------------------

    def refresh(self) -> None:
        """Reload in the background if index.json changed; never blocks."""
        now = time.monotonic()
        if self.loading or now - self.last_check < INDEX_RECHECK_SECONDS:
            return
        self.last_check = now
        try:
            mtime = self.manifest.stat().st_mtime
        except OSError as exc:
            self.error = f"no index at {self.manifest} ({exc.strerror})"
            return
        if mtime == self.loaded_mtime:
            return
        self.loading = True
        threading.Thread(target=self._load, args=(mtime,), daemon=True).start()

    def _load(self, mtime: float) -> None:
        started = time.monotonic()
        try:
            manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
            by_path: Dict[str, Entry] = {}
            by_id: Dict[str, Entry] = {}
            unreadable = []
            for space in manifest.get("spaces", []):
                try:
                    # one space at a time, slimmed immediately: the largest
                    # file is tens of MB of JSON, several hundred MB parsed
                    data = json.loads((self.root / space["file"]).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    unreadable.append(space["key"])
                    continue
                for page in data.get("pages", []):
                    entry = self._entry(page, space["key"])
                    by_path[entry.path] = entry
                    by_id[entry.id] = entry
                del data
            if unreadable:
                self._fallback(unreadable, by_path, by_id)
            authors: Dict[str, set] = {"": set()}
            for entry in by_id.values():
                names = {n for n in (entry.created_by, entry.updated_by) if n}
                authors[""] |= names
                authors.setdefault(entry.space, set()).update(names)
            with self.lock:
                self.by_path, self.by_id = by_path, by_id
                self.spaces = manifest.get("spaces", [])
                self.unreadable = unreadable
                self.authors = {k: sorted(v, key=fold) for k, v in authors.items()}
                self.loaded_mtime = mtime
                self.error = ""
            note = f"; from pages.json only: {', '.join(unreadable)}" if unreadable else ""
            log(f"index: {len(by_path)} pages in {time.monotonic() - started:.1f}s{note}")
            if self.on_loaded:
                self.on_loaded(by_id)
        except Exception as exc:  # keep serving pages without an index
            self.error = f"index failed to load: {exc}"
            log(self.error)
        finally:
            self.loading = False

    @staticmethod
    def _entry(page: dict, space_key: str) -> Entry:
        title = page.get("title") or Path(page["path"]).stem
        updated_by = (page.get("updatedBy") or {}).get("displayName") or ""
        created_by = (page.get("createdBy") or {}).get("displayName") or ""
        version = (page.get("version") or {}).get("number") or 0
        return Entry(
            id=str(page["id"]),
            title=title,
            path=page["path"],
            space=space_key,
            parent=page.get("parentId"),
            children=[str(c) for c in page.get("childIds") or []],
            position=page.get("position") or 0,
            updated=(page.get("updated") or "")[:10],
            updated_by=updated_by,
            created=(page.get("created") or "")[:10],
            created_by=created_by,
            url=page.get("url") or "",
            labels=[l if isinstance(l, str) else l.get("name", "")
                    for l in page.get("labels") or []],
            key=fold(title),
            author_keys=tuple(fold(n) for n in {created_by, updated_by} if n),
            stamp=f"{version}|{page.get('updated') or ''}|{page['path']}",
        )

    def _fallback(self, keys: List[str], by_path: Dict[str, Entry],
                  by_id: Dict[str, Entry]) -> None:
        """Titles from file names for spaces whose own index file is unreadable.

        Seen in practice: a share backed by a Windows-style SMB server cannot
        hold "CON.json" (CON is a reserved device name) and stores it under a
        mangled short name instead.
        """
        try:
            pages = json.loads((self.root / "index" / "pages.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        wanted = set(keys)
        for page_id, (space, path) in pages.items():
            if space in wanted and path not in by_path:
                stem = Path(path).stem
                entry = Entry(id=str(page_id), title=stem, path=path, space=space,
                              key=fold(stem), stamp=f"||{path}")
                by_path[path] = entry
                by_id[entry.id] = entry

    # -- queries ------------------------------------------------------------

    def get(self, rel: str) -> Optional[Entry]:
        return self.by_path.get(rel)

    def children(self, entry: Entry) -> List[Entry]:
        kids = [self.by_id[c] for c in entry.children if c in self.by_id]
        return sorted(kids, key=lambda e: (e.position, e.key))

    def title_search(self, query: "Query", filters: "Filters") -> List[Entry]:
        """Titles containing every term and no excluded one, best match first."""
        terms = [fold(t) for t in query.terms]
        excluded = [fold(t) for t in query.excluded]
        whole = " ".join(terms)
        hits = []
        for entry in self.by_id.values():
            key = entry.key
            if (all(t in key for t in terms) and not any(t in key for t in excluded)
                    and filters.match(entry)):
                rank = 0 if key == whole else 1 if key.startswith(whole) else 2
                hits.append((rank, len(key), key, entry))
        hits.sort(key=lambda h: h[:3])
        return [h[3] for h in hits]

    def filtered(self, filters: "Filters") -> List[Entry]:
        return [e for e in self.by_id.values() if filters.match(e)]

    def ancestors(self, entry: Entry, limit: int = 3) -> List[Entry]:
        chain = []
        cur = entry
        while cur.parent and cur.parent in self.by_id and len(chain) < limit:
            cur = self.by_id[cur.parent]
            chain.append(cur)
        return list(reversed(chain))


# --------------------------------------------------------------------------
# search: query parsing, filters, full-text index
# --------------------------------------------------------------------------

# a "quoted phrase" (closing quote optional) or a bare word; either may be
# prefixed with "-" to exclude it
TOKEN = re.compile(r'(-?)"([^"]+)"?|(\S+)')
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass
class Query:
    terms: List[str] = field(default_factory=list)      # words and phrases
    phrases: set = field(default_factory=set)           # which terms were quoted
    excluded: List[str] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> "Query":
        q = cls()
        for m in TOKEN.finditer(text):
            if m.group(2) is not None:
                neg, term, phrase = m.group(1) == "-", m.group(2).strip(), True
            else:
                word = m.group(3)
                neg, term, phrase = word.startswith("-"), word.lstrip("-").strip('"'), False
            if not any(c.isalnum() for c in term):
                continue  # punctuation alone tokenizes to nothing in FTS5
            if neg:
                q.excluded.append(term)
            else:
                q.terms.append(term)
                if phrase:
                    q.phrases.add(term)
        return q

    def fts(self) -> str:
        """FTS5 MATCH expression: AND of all terms, words prefix-matched."""
        def quoted(t: str) -> str:
            return '"' + t.replace('"', '""') + '"'
        expr = " ".join(quoted(t) + ("" if t in self.phrases else "*") for t in self.terms)
        for t in self.excluded:
            expr += " NOT " + quoted(t)
        return expr


@dataclass
class Filters:
    space: str = ""
    author: str = ""
    field: str = "updated"        # which date the range applies to
    since: str = ""               # YYYY-MM-DD, inclusive
    until: str = ""

    def __post_init__(self) -> None:
        self.field = "created" if self.field == "created" else "updated"
        self.since = self.since if DATE.fullmatch(self.since) else ""
        self.until = self.until if DATE.fullmatch(self.until) else ""
        self._author_terms = fold(self.author).split()

    @property
    def any(self) -> bool:
        return bool(self.space or self._author_terms or self.since or self.until)

    def match(self, e: Entry) -> bool:
        if self.space and e.space != self.space:
            return False
        if self._author_terms and not any(
                all(t in name for t in self._author_terms) for name in e.author_keys):
            return False
        if self.since or self.until:
            day = e.created if self.field == "created" else e.updated
            if not day or (self.since and day < self.since) or (self.until and day > self.until):
                return False
        return True


# link targets may hold one level of parentheses: "(Guide%20(v2).md)"
TARGET = r"\((?:[^()]|\([^()]*\))*\)"
IMAGE = re.compile(r"!\[[^\]]*\]" + TARGET)
LINK = re.compile(r"\[([^\]]*)\]" + TARGET)
TAG = re.compile(r"<[^>]+>")
# (?<!\\): an escaped \* or \| is text, unescaped below
MARKUP = re.compile(r"^#{1,6}\s|(?<!\\)(?:\|+|\*{1,3}|`+)|-{3,}|={3,}", re.M)
ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|<>~])")   # Markdown's \[ \* ...


def plain_text(markdown: str) -> str:
    """Page text as a reader sees it: no front matter, link targets or markup.

    Link targets are mostly relative paths and Confluence URLs; indexing them
    would make every page "contain" the names of the pages it links to.
    """
    _meta, body = split_front_matter(markdown)
    body = IMAGE.sub(" ", body)
    body = LINK.sub(r"\1", body)
    body = TAG.sub(" ", body)
    body = MARKUP.sub(" ", body)
    body = ESCAPE.sub(r"\1", body)
    return " ".join(body.split())


def snippet(text: str, terms: List[str], width: int = 240) -> str:
    """HTML excerpt around the best match, with every match <mark>ed."""
    if not text:
        return ""
    pats = [re.escape(t).replace(r"\ ", r"\s+") for t in sorted(terms, key=len, reverse=True)]
    rx = re.compile(r"(?<!\w)(?:%s)" % "|".join(pats), re.I) if pats else None
    # the window holding the most distinct terms, earliest on a tie: the
    # first match is usually the breadcrumb or title at the top of the page
    lead = width // 3             # context shown before the match
    hit, best = None, 0
    for m in rx.finditer(text) if rx else ():
        lo = max(0, m.start() - lead)
        found = {x.group().casefold() for x in rx.finditer(text, lo, lo + width)}
        if len(found) > best:
            hit, best = m, len(found)
            if best >= len(terms):
                break
    start = 0
    if hit and hit.start() > lead:
        start = hit.start() - lead
        space = text.find(" ", start, hit.start())
        start = space + 1 if space >= 0 else start
    end = min(len(text), start + width)
    if end < len(text):
        space = text.rfind(" ", start, end)
        end = space if space > start else end
    window = text[start:end]
    out, pos = [], 0
    for m in rx.finditer(window) if rx else ():
        out += [html.escape(window[pos:m.start()]), f"<mark>{html.escape(m.group())}</mark>"]
        pos = m.end()
    out.append(html.escape(window[pos:]))
    return ("… " if start else "") + "".join(out) + (" …" if end < len(text) else "")


def default_search_db(root: Path) -> Path:
    base = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    # one file per wiki root, so two exports never share an index
    tag = hashlib.sha1(str(root).encode()).hexdigest()[:10]
    return base / "wiki-server" / f"fulltext-{tag}.sqlite"


class FullText:
    """SQLite FTS5 index of page text, synced to the WikiIndex in the background.

    The FTS table is contentless (content=''): it holds the inverted index
    but not the text itself, which roughly halves its size.  Snippets are cut
    from the Markdown files for the few results actually shown.  Row ids are
    Confluence page ids, so a hit maps straight back to an index entry.
    """

    def __init__(self, path: Path, root: Path):
        self.path = path
        self.root = root
        self.lock = threading.Lock()
        self.running = False
        self.pending: Optional[Dict[str, Entry]] = None
        self.todo = self.done = 0
        self.indexed = 0
        self.error = ""
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            path.touch(mode=0o600)  # SQLite gives its -wal/-shm files these modes too
        con = self._connect()
        try:
            con.execute("PRAGMA journal_mode=WAL")  # readers never wait on the indexer
            con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
            meta = dict(con.execute("SELECT key, value FROM meta"))
            if meta.get("schema") != FTS_SCHEMA or meta.get("root") != str(root):
                con.executescript("DROP TABLE IF EXISTS docs; DROP TABLE IF EXISTS fts;")
                con.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, stamp TEXT NOT NULL)")
                con.execute("CREATE VIRTUAL TABLE fts USING fts5(title, body, content='', "
                            "contentless_delete=1, tokenize='unicode61 remove_diacritics 2')")
                con.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                                [("schema", FTS_SCHEMA), ("root", str(root))])
                con.commit()
            self.indexed = con.execute("SELECT count(*) FROM docs").fetchone()[0]
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    # -- syncing ------------------------------------------------------------

    def sync(self, entries: Dict[str, Entry]) -> None:
        """Bring the index in line with these entries; returns at once."""
        with self.lock:
            if self.running:
                self.pending = entries  # picked up when the current run ends
                return
            self.running = True
        threading.Thread(target=self._run, args=(entries,), daemon=True).start()

    def _run(self, entries: Optional[Dict[str, Entry]]) -> None:
        while entries is not None:
            try:
                self._sync(entries)
                self.error = ""
            except Exception as exc:  # search by title keeps working regardless
                self.error = f"full-text index failed: {exc}"
                log(self.error)
            with self.lock:
                entries, self.pending = self.pending, None
                if entries is None:
                    self.running = False

    def _read(self, entry: Entry) -> Optional[str]:
        try:
            return plain_text((self.root / entry.path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None  # not recorded, so the next sync tries again

    def _sync(self, entries: Dict[str, Entry]) -> None:
        started = time.monotonic()
        con = self._connect()
        try:
            have = dict(con.execute("SELECT id, stamp FROM docs"))
            want = {int(e.id): e for e in entries.values() if e.id.isdigit()}
            gone = [i for i in have if i not in want]
            stale = [e for i, e in want.items() if have.get(i) != e.stamp]
            for i in gone:
                con.execute("DELETE FROM fts WHERE rowid = ?", (i,))
                con.execute("DELETE FROM docs WHERE id = ?", (i,))
            con.commit()
            self.todo, self.done = len(stale), 0
            if not stale and not gone:
                return
            log(f"full text: indexing {len(stale):,} page(s), dropping {len(gone):,}")
            with ThreadPoolExecutor(FTS_READERS) as pool:
                for at in range(0, len(stale), FTS_BATCH):
                    batch = stale[at:at + FTS_BATCH]
                    for entry, text in zip(batch, pool.map(self._read, batch)):
                        if text is None:
                            continue
                        rowid = int(entry.id)
                        con.execute("DELETE FROM fts WHERE rowid = ?", (rowid,))
                        con.execute("INSERT INTO fts(rowid, title, body) VALUES (?, ?, ?)",
                                    (rowid, entry.title, text))
                        con.execute("INSERT OR REPLACE INTO docs VALUES (?, ?)", (rowid, entry.stamp))
                    con.commit()
                    self.done += len(batch)
            con.execute("INSERT INTO fts(fts) VALUES ('optimize')")  # merge segments
            con.commit()
            self.indexed = con.execute("SELECT count(*) FROM docs").fetchone()[0]
            log(f"full text: {self.indexed:,} pages indexed, "
                f"{time.monotonic() - started:.0f}s")
        finally:
            self.todo = self.done = 0
            con.close()

    # -- queries ------------------------------------------------------------

    def search(self, query: Query) -> List[str]:
        """Page ids matching the query, best first (title hits weigh 5x)."""
        con = self._connect()
        try:
            rows = con.execute("SELECT rowid FROM fts WHERE fts MATCH ? "
                               "ORDER BY bm25(fts, 5.0, 1.0)", (query.fts(),))
            return [str(r[0]) for r in rows]
        finally:
            con.close()

    def status(self) -> str:
        if self.error:
            return self.error
        if self.todo:
            return (f"Full-text index is updating ({self.done:,} of {self.todo:,} pages read); "
                    "page-text results may be incomplete until it finishes.")
        if not self.indexed:
            return "Full-text index is being prepared; page-text results will appear shortly."
        return ""


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

CSS = """
:root{--bg:#fff;--fg:#1d1d1f;--muted:#6e6e73;--line:#d2d2d7;--link:#0066cc;
--code:#f5f5f7;--bar:rgba(255,255,255,.92);--mark:#fff3a3}
@media (prefers-color-scheme:dark){:root{--bg:#000;--fg:#f5f5f7;--muted:#a1a1a6;
--line:#38383a;--link:#4da3ff;--code:#1c1c1e;--bar:rgba(0,0,0,.88);--mark:#5c4d00}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);
font:17px/1.55 -apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;
padding-bottom:env(safe-area-inset-bottom)}
a{color:var(--link);text-decoration:none}
a:active{opacity:.6}
header{position:sticky;top:0;z-index:5;background:var(--bar);
-webkit-backdrop-filter:saturate(180%) blur(20px);backdrop-filter:saturate(180%) blur(20px);
border-bottom:1px solid var(--line);padding:8px 16px;
padding-top:max(8px,env(safe-area-inset-top))}
header form{display:flex;gap:8px;align-items:center;max-width:820px;margin:0 auto}
header .home{font-size:22px;line-height:1}
header input{flex:1;min-width:0;font:inherit;font-size:16px;padding:7px 12px;
border-radius:10px;border:1px solid var(--line);background:var(--code);color:var(--fg)}
main{max-width:820px;margin:0 auto;padding:12px 16px 40px;overflow-wrap:anywhere}
h1{font-size:1.6em;line-height:1.25;margin:.6em 0 .4em}
h2{font-size:1.3em;margin:1.4em 0 .4em}
h3,h4{margin:1.2em 0 .3em}
img,video{max-width:100%;height:auto;border-radius:6px}
pre{background:var(--code);padding:12px;border-radius:8px;overflow-x:auto;font-size:14px}
code{font:14px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--code);
padding:.1em .3em;border-radius:4px}
pre code{padding:0;background:none}
table{display:block;overflow-x:auto;border-collapse:collapse;font-size:15px;margin:1em 0;
-webkit-overflow-scrolling:touch}
th,td{border:1px solid var(--line);padding:6px 8px;vertical-align:top;min-width:90px}
th{background:var(--code);text-align:left}
blockquote{margin:1em 0;padding:.2em 1em;border-left:4px solid var(--line);color:var(--muted)}
mark{background:var(--mark)!important;color:inherit}
hr{border:0;border-top:1px solid var(--line);margin:2em 0}
.meta{color:var(--muted);font-size:14px}
.box{margin-top:2em;border-top:1px solid var(--line);padding-top:.6em}
.box h2{font-size:1em;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
ul.list{list-style:none;padding:0;margin:0}
ul.list li{border-bottom:1px solid var(--line)}
ul.list a{display:block;padding:11px 0}
ul.list .sub{display:block;color:var(--muted);font-size:13px;margin-top:2px}
.count{color:var(--muted);font-size:14px;float:right;margin-left:8px}
.notice{background:var(--code);border-radius:8px;padding:10px 12px;font-size:15px}
header .adv{font-size:15px;white-space:nowrap}
ul.list .snip{display:block;color:var(--fg);font-size:14px;line-height:1.45;margin-top:4px}
form.search{margin:4px 0 14px}
form.search input,form.search select,form.search button{font:inherit;font-size:16px;
color:var(--fg);background:var(--code);border:1px solid var(--line);border-radius:10px;
padding:7px 10px;min-width:0}
form.search input[type=search]{width:100%}
form.search .seg{display:flex;gap:16px;margin:10px 0;font-size:15px}
form.search details{margin:6px 0 10px;border:1px solid var(--line);border-radius:10px;
padding:6px 12px}
form.search summary{color:var(--link);font-size:15px;padding:4px 0;cursor:pointer}
form.search .grid{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:8px 10px;
align-items:center;margin:8px 0 6px;font-size:15px}
form.search .grid label{white-space:nowrap;overflow-wrap:normal}
form.search .grid input,form.search .grid select{width:100%;max-width:100%}
form.search .dates{display:flex;gap:6px;align-items:center;min-width:0;grid-column:1/-1}
form.search .dates input{flex:1 1 0;width:0;min-width:0}
form.search button{background:var(--link);color:#fff;border:0;padding:8px 18px}
.pager{display:flex;justify-content:space-between;margin-top:14px;font-size:15px}
"""


def page(title: str, body: str, query: str = "", space: str = "",
         search_box: bool = True) -> bytes:
    if search_box:
        hidden = f'<input type="hidden" name="space" value="{html.escape(space)}">' if space else ""
        placeholder = f"Search {html.escape(space)} titles" if space else "Search page titles"
        adv = "/search?" + urlencode({"space": space}) if space else "/search"
        bar = (f'<input type="search" name="q" value="{html.escape(query)}" '
               f'placeholder="{placeholder}" autocomplete="off" autocorrect="off" '
               f'enterkeyhint="search">{hidden}'
               f'<a class="adv" href="{html.escape(adv)}">More…</a>')
    else:
        bar = ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Wiki">
<meta name="color-scheme" content="light dark">
<title>{html.escape(title)}</title><style>{CSS}</style></head>
<body><header><form action="/search" method="get">
<a class="home" href="/" aria-label="Home">⌂</a>{bar}
</form></header><main>{body}</main></body></html>""".encode("utf-8")


def href(rel: str) -> str:
    return "/" + quote(rel)


def split_front_matter(text: str) -> Tuple[Dict[str, str], str]:
    """cme's YAML header is flat key: value pairs; no YAML library needed."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.strip().strip("'\"")
    return meta, text[end + 5:]


@functools.lru_cache(maxsize=256)
def render_markdown(path: str, mtime: float) -> Tuple[Dict[str, str], str]:
    # keyed on mtime, so a re-exported page is re-rendered automatically
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    meta, body = split_front_matter(text)
    return meta, MD.render(body)


def entry_link(entry: Entry, index: WikiIndex, show_path: bool = False) -> str:
    sub = ""
    if show_path:
        trail = " › ".join(a.title for a in index.ancestors(entry))
        sub = f'<span class="sub">{html.escape(entry.space)}{" · " + html.escape(trail) if trail else ""}</span>'
    count = f'<span class="count">{len(entry.children)}</span>' if entry.children else ""
    return f'<li><a href="{href(entry.path)}">{count}{html.escape(entry.title)}{sub}</a></li>'


def result_item(entry: Entry, index: WikiIndex, date_field: str, excerpt: str = "") -> str:
    """A search hit: title, where it lives, who and when, and a text excerpt."""
    trail = " › ".join(a.title for a in index.ancestors(entry))
    where = html.escape(entry.space) + (" · " + html.escape(trail) if trail else "")
    if date_field == "created":
        day, who, verb = entry.created, entry.created_by, "created"
    else:
        day, who, verb = entry.updated, entry.updated_by, "updated"
    when = " ".join(p for p in (verb if day or who else "", day,
                                 "by " + who if who else "") if p)
    snip = f'<span class="snip">{excerpt}</span>' if excerpt else ""
    return (f'<li><a href="{href(entry.path)}">{html.escape(entry.title)}'
            f'<span class="sub">{where}</span>'
            f'{f"<span class=sub>{html.escape(when)}</span>" if when else ""}{snip}</a></li>')


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "wiki-server"
    root: Path
    index: WikiIndex
    fulltext: Optional[FullText] = None
    password: str = ""
    quiet = False

    # -- plumbing -----------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:
        if not self.quiet:
            log(f"{self.address_string()} {fmt % args}")

    def authorized(self) -> bool:
        if not self.password:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _user, _, given = base64.b64decode(header[6:]).decode("utf-8").partition(":")
            except ValueError:
                given = ""
            if hmac.compare_digest(given.encode(), self.password.encode()):
                return True
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="wiki", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def send_html(self, body: bytes, status: int = 200, mtime: Optional[float] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Pages carry raw HTML from Confluence; no script may run, ever.
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' https: data:; "
                         "media-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "script-src 'none'; frame-src 'none'; object-src 'none'")
        self.send_header("Cache-Control", "no-cache")
        if mtime is not None:
            self.send_header("Last-Modified", formatdate(mtime, usegmt=True))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.MOVED_PERMANENTLY)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def not_found(self, rel: str) -> None:
        body = (f"<h1>Not in this export</h1><p class='notice'>{html.escape(rel or '/')}</p>"
                "<p>The link points at a page that was not exported - often one in a "
                "space outside this set, or one the export could not read.</p>"
                # no history.back(): the CSP forbids all script, by design
                "<p>Use the browser's back button, or go <a href='/'>Home</a>.</p>")
        self.send_html(page("Not found", body), HTTPStatus.NOT_FOUND)

    def not_modified(self, mtime: float) -> bool:
        since = self.headers.get("If-Modified-Since")
        if not since:
            return False
        try:
            if int(mtime) <= parsedate_to_datetime(since).timestamp():
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.end_headers()
                return True
        except (TypeError, ValueError):
            pass
        return False

    # -- routing ------------------------------------------------------------

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if not self.authorized():
            return
        self.index.refresh()
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        if url.path == "/":
            return self.home()
        if url.path == "/search":
            return self.search({k: v[0].strip() for k, v in params.items()})
        rel = unquote(url.path).lstrip("/")
        target = (self.root / rel).resolve()
        # resolve() collapses "..": anything outside the root is refused
        if not target.is_relative_to(self.root) or target == self.root:
            return self.not_found(rel)
        if rel.split("/", 1)[0] in ("index", "index.json", "confluence-lock.json"):
            return self.not_found(rel)
        try:
            if target.is_dir():
                if not url.path.endswith("/"):
                    # relative links inside a listing resolve against the slash
                    return self.redirect(url.path + "/")
                return self.listing(target, rel.rstrip("/"))
            if target.is_file():
                if target.suffix.lower() == ".md":
                    return self.markdown(target, rel)
                return self.file(target)
        except OSError as exc:  # flaky share: say so rather than hang up
            return self.send_html(page("Read error", f"<h1>Could not read</h1><p class='notice'>"
                                       f"{html.escape(str(exc))}</p>"), HTTPStatus.BAD_GATEWAY)
        return self.not_found(rel)

    # -- views --------------------------------------------------------------

    def status_notice(self) -> str:
        idx = self.index
        if idx.loading and not idx.by_path:
            return "<p class='notice'>Index loading - search and child lists appear in a moment.</p>"
        if idx.error and not idx.by_path:
            return f"<p class='notice'>{html.escape(idx.error)}</p>"
        return ""

    def home(self) -> None:
        idx = self.index
        items = []
        spaces = idx.spaces or [{"key": "", "name": d.name, "pages": 0}
                                for d in sorted(self.root.iterdir())
                                if d.is_dir() and d.name != "index"]
        for space in spaces:
            name = space.get("name", "")
            count = f'<span class="count">{space["pages"]:,}</span>' if space.get("pages") else ""
            sub = f'<span class="sub">{html.escape(space["key"])}</span>' if space.get("key") else ""
            items.append(f'<li><a href="{href(name)}/">{count}{html.escape(name)}{sub}</a></li>')
        total = sum(s.get("pages", 0) for s in spaces)
        body = (f"<h1>Confluence wiki</h1>{self.status_notice()}"
                f"<p class='meta'>{len(spaces)} spaces · {total:,} pages · "
                f"<a href='/search'>Search text, authors, dates ›</a></p>"
                f"<ul class='list'>{''.join(items)}</ul>")
        self.send_html(page("Wiki", body))

    def search_form(self, p: Dict[str, str], filters: Filters) -> str:
        """The full search form.  Plain HTML: the CSP allows no script."""
        def sel(name: str, value: str, label: str) -> str:
            on = " selected" if p.get(name, "") == value else ""
            return f'<option value="{html.escape(value)}"{on}>{html.escape(label)}</option>'

        def val(name: str) -> str:
            return html.escape(p.get(name, ""))

        text_mode = p.get("in") == "text"
        spaces = "".join(sel("space", s["key"], f'{s.get("name", s["key"])} ({s["key"]})')
                         for s in sorted(self.index.spaces, key=lambda s: fold(s.get("name", ""))))
        # native autocomplete on iOS; scoped to the space to keep it short
        names = self.index.authors.get(filters.space) or self.index.authors.get("", [])
        datalist = "".join(f'<option value="{html.escape(n)}">' for n in names)
        is_open = " open" if filters.any or p.get("sort") else ""
        return f"""<form class="search" action="/search" method="get">
<input type="search" name="q" value="{val('q')}"{'' if p else ' autofocus'} autocomplete="off"
 autocorrect="off" enterkeyhint="search"
 placeholder="words, &quot;exact phrase&quot;, -exclude">
<div class="seg">
<label><input type="radio" name="in" value="title"{'' if text_mode else ' checked'}> Titles</label>
<label><input type="radio" name="in" value="text"{' checked' if text_mode else ''}> Page text</label>
</div>
<details{is_open}><summary>Filters</summary><div class="grid">
<label for="f-space">Space</label>
<select id="f-space" name="space">{sel('space', '', 'All spaces')}{spaces}</select>
<label for="f-author">Author</label>
<input id="f-author" name="author" value="{val('author')}" list="authors"
 autocomplete="off" autocorrect="off" placeholder="created or last edited by">
<label for="f-date">Date</label>
<select id="f-date" name="date">{sel('date', 'updated', 'Last updated')}{sel('date', 'created', 'Created')}</select>
<div class="dates"><input type="date" name="from" value="{val('from')}" aria-label="from">
– <input type="date" name="to" value="{val('to')}" aria-label="to"></div>
<label for="f-sort">Sort</label>
<select id="f-sort" name="sort">{sel('sort', '', 'Best match')}{sel('sort', 'newest', 'Newest first')}{sel('sort', 'oldest', 'Oldest first')}</select>
</div></details>
<button type="submit">Search</button>
<datalist id="authors">{datalist}</datalist>
</form>"""

    def search(self, p: Dict[str, str]) -> None:
        idx, ft = self.index, self.fulltext
        query = Query.parse(p.get("q", ""))
        filters = Filters(space=p.get("space", ""), author=p.get("author", ""),
                          field=p.get("date", ""), since=p.get("from", ""),
                          until=p.get("to", ""))
        text_mode = p.get("in") == "text"
        sort = p.get("sort", "")
        try:
            start = max(0, int(p.get("start", "0")))
        except ValueError:
            start = 0

        notices: List[str] = []
        hits: List[Entry] = []
        searched = bool(query.terms) or filters.any
        if query.terms and text_mode:
            if ft is None:
                notices.append("Page-text search is turned off (--no-fulltext).")
            else:
                if ft.status():
                    notices.append(ft.status())
                try:
                    by_id = idx.by_id
                    hits = [e for e in (by_id.get(i) for i in ft.search(query))
                            if e and filters.match(e)]
                except sqlite3.Error as exc:
                    notices.append(f"Search failed: {exc}")
        elif query.terms:
            hits = idx.title_search(query, filters)
        elif filters.any:
            hits = idx.filtered(filters)
            sort = sort or "newest"   # no relevance without words

        if sort in ("newest", "oldest"):
            def day(e: Entry) -> str:
                return e.created if filters.field == "created" else e.updated
            hits.sort(key=lambda e: (day(e), e.key), reverse=(sort == "newest"))

        shown = hits[start:start + PAGE_SIZE]
        excerpts: Dict[str, str] = {}
        if text_mode and shown:
            # read only the files on screen, in parallel: the share is slow
            # per file, not per byte
            def cut(e: Entry) -> str:
                try:
                    text = plain_text((self.root / e.path).read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    return ""
                return snippet(text, query.terms)
            with ThreadPoolExecutor(FTS_READERS) as pool:
                excerpts = dict(zip((e.id for e in shown), pool.map(cut, shown)))

        parts = ["<h1>Search</h1>", self.status_notice(), self.search_form(p, filters)]
        parts += [f"<p class='notice'>{html.escape(n)}</p>" for n in notices]
        if not searched:
            parts.append("<p class='meta'>Titles is quick and matches part of a title. "
                         "Page text searches every word on every page (words match as "
                         "prefixes: <i>deploy</i> finds <i>deployment</i>). "
                         "Filters work with either, or on their own: an author alone "
                         "lists their pages, newest first.</p>")
        elif not hits:
            parts.append("<p class='meta'>Nothing matches.</p>")
            if query.terms and not text_mode:
                alt = "/search?" + urlencode({**p, "in": "text", "start": 0})
                parts.append(f"<p><a href='{html.escape(alt)}'>Search page text instead ›</a></p>")
        else:
            what = "page(s)" if text_mode or not query.terms else "title(s)"
            span = (f"{start + 1:,}–{start + len(shown):,} of {len(hits):,}"
                    if len(hits) > PAGE_SIZE else f"{len(hits):,}")
            parts.append(f"<p class='meta'>{span} {what}</p><ul class='list'>"
                         + "".join(result_item(e, idx, filters.field, excerpts.get(e.id, ""))
                                   for e in shown) + "</ul>")
            nav = []
            if start > 0:
                prev = "/search?" + urlencode({**p, "start": max(0, start - PAGE_SIZE)})
                nav.append(f"<a href='{html.escape(prev)}'>‹ Previous</a>")
            else:
                nav.append("<span></span>")
            if start + PAGE_SIZE < len(hits):
                nxt = "/search?" + urlencode({**p, "start": start + PAGE_SIZE})
                nav.append(f"<a href='{html.escape(nxt)}'>Next ›</a>")
            parts.append(f"<div class='pager'>{''.join(nav)}</div>")
        title = f"Search: {p['q']}" if p.get("q") else "Search"
        self.send_html(page(title, "".join(parts), search_box=False))

    def markdown(self, target: Path, rel: str) -> None:
        mtime = target.stat().st_mtime
        if self.not_modified(mtime):
            return
        meta, rendered = render_markdown(str(target), mtime)
        entry = self.index.get(rel)
        title = entry.title if entry else meta.get("title") or target.stem

        footer = []
        when = (entry.updated if entry else "") or meta.get("confluence_last_modified", "")[:10]
        who = (entry.updated_by if entry else "") or meta.get("confluence_last_modified_by", "")
        if when or who:
            footer.append(f"Updated {html.escape(when)}{' by ' + html.escape(who) if who else ''}")
        url = (entry.url if entry else "") or meta.get("confluence_webui_url", "")
        if url:
            footer.append(f'<a href="{html.escape(url)}">Open in Confluence ↗</a>')
        if entry and entry.labels:
            footer.append("Labels: " + ", ".join(html.escape(l) for l in entry.labels if l))

        kids = self.index.children(entry) if entry else []
        if kids:
            child_html = "".join(entry_link(k, self.index) for k in kids)
        else:
            # no index entry, or one without childIds: cme puts a page's
            # children in a directory named after the page
            child_html = self.dir_items(target.with_suffix(""))
        children = (f"<section class='box'><h2>Child pages</h2><ul class='list'>{child_html}</ul></section>"
                    if child_html else "")
        meta_html = f"<section class='box meta'>{'<br>'.join(footer)}</section>" if footer else ""
        space = entry.space if entry else meta.get("confluence_space_key", "")
        self.send_html(page(title, rendered + children + meta_html, space=space), mtime=mtime)

    def dir_items(self, directory: Path) -> str:
        """List a directory's pages (titled from the index) and loose folders."""
        if not directory.is_dir():
            return ""
        entries = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        pages, folders = [], []
        stems = {p.stem for p in entries if p.is_file() and p.suffix == ".md"}
        for p in entries:
            rel = p.relative_to(self.root).as_posix()
            if p.is_file() and p.suffix == ".md":
                entry = self.index.get(rel)
                if entry:
                    pages.append((entry.position, entry.key, entry_link(entry, self.index)))
                else:
                    pages.append((0, fold(p.stem), f'<li><a href="{href(rel)}">{html.escape(p.stem)}</a></li>'))
            elif p.is_dir() and p.name not in stems and not p.name.startswith("."):
                # a page's child directory is reached through the page itself
                folders.append(f'<li><a href="{href(rel)}/">📁 {html.escape(p.name)}</a></li>')
        pages.sort(key=lambda t: t[:2])
        return "".join(t[2] for t in pages) + "".join(folders)

    def listing(self, target: Path, rel: str) -> None:
        items = self.dir_items(target)
        up = rel.rsplit("/", 1)[0] if "/" in rel else ""
        up_link = f'<a href="{href(up)}/">‹ {html.escape(up.rsplit("/", 1)[-1])}</a>' if up else '<a href="/">‹ Home</a>'
        body = (f"<p class='meta'>{up_link}</p><h1>{html.escape(target.name)}</h1>"
                f"{self.status_notice()}<ul class='list'>{items or '<li>Empty</li>'}</ul>")
        space = next((s["key"] for s in self.index.spaces
                      if s.get("name") == rel.split("/", 1)[0]), "")
        self.send_html(page(target.name, body, space=space))

    def file(self, target: Path) -> None:
        """Attachments and images, with Range support (Safari needs it for video)."""
        stat = target.stat()
        if self.not_modified(stat.st_mtime):
            return
        size = stat.st_size
        start, end = 0, size - 1
        status = HTTPStatus.OK
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if match and size and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
            else:  # suffix range: the last N bytes
                start = max(size - int(match.group(2)), 0)
            if start > end or start >= size:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT
        length = end - start + 1 if size else 0
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", formatdate(stat.st_mtime, usegmt=True))
        self.send_header("Cache-Control", "max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        if ctype in ("text/html", "image/svg+xml"):
            # an attachment must not run script in this origin
            self.send_header("Content-Security-Policy", "script-src 'none'; sandbox")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with target.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(CHUNK, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return  # Safari routinely abandons media requests
                remaining -= len(chunk)


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def lan_addresses(port: int) -> List[str]:
    urls = []
    host = socket.gethostname()
    if host:
        urls.append(f"http://{host if host.endswith('.local') else host + '.local'}:{port}")
    try:
        # a UDP "connect" sends nothing; it just picks the outbound interface
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            urls.append(f"http://{s.getsockname()[0]}:{port}")
    except OSError:
        pass
    return urls


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", nargs="?", type=Path,
                        default=Path(os.environ.get("CONFLUENCE_WIKI_ROOT", HERE / "wiki")),
                        help="export root (default: ./wiki or $CONFLUENCE_WIKI_ROOT)")
    parser.add_argument("--host", default="0.0.0.0",
                        help="interface to listen on (default: all, so a phone can reach it)")
    parser.add_argument("-p", "--port", type=int, default=8765)
    parser.add_argument("-q", "--quiet", action="store_true", help="no per-request log")
    parser.add_argument("--search-db", type=Path,
                        default=os.environ.get("WIKI_SEARCH_DB") or None,
                        help="full-text index file, on LOCAL disk "
                             "(default: ~/Library/Caches/wiki-server/, or $WIKI_SEARCH_DB)")
    parser.add_argument("--no-fulltext", action="store_true",
                        help="no page-text search (titles, authors and dates still work)")
    args = parser.parse_args()

    root = args.root.resolve()
    if not root.is_dir():
        sys.exit(f"no wiki at {root} - is the share mounted?")

    try:
        sys.path.insert(0, str(HERE))
        from confluence_api import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    Handler.root = root
    Handler.index = WikiIndex(root)
    Handler.password = os.environ.get("WIKI_PASSWORD", "")
    Handler.quiet = args.quiet
    if not args.no_fulltext:
        db = (args.search_db or default_search_db(root)).expanduser()
        try:
            Handler.fulltext = FullText(db, root)
            Handler.index.on_loaded = Handler.fulltext.sync
            log(f"full-text index: {db}")
        except (OSError, sqlite3.Error) as exc:
            log(f"full-text search off: cannot open {db} ({exc})")
    Handler.index.refresh()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    log(f"serving {root}")
    log(f"  http://localhost:{args.port}")
    if args.host in ("0.0.0.0", "::"):
        for url in lan_addresses(args.port):
            log(f"  {url}")
    if not Handler.password and args.host not in ("127.0.0.1", "localhost", "::1"):
        log("  no WIKI_PASSWORD set: anyone on this network can read the wiki")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
