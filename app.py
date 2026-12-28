import os
import re
import json
import sqlite3
import time
import html
from contextlib import contextmanager
from typing import Optional
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

DB_PATH = os.getenv("WHITEPAGE_DB", "whitepage.db")
CATALOG_TTL = 300
CATALOG_CACHE: dict[tuple, tuple[float, list[dict]]] = {}

app = FastAPI(title="WhitePage", version="2.0")


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS books (
            id TEXT PRIMARY KEY,
            source TEXT,
            title TEXT,
            author TEXT,
            cover_url TEXT,
            text_url TEXT,
            subjects_json TEXT,
            genre TEXT,
            downloads INTEGER DEFAULT 0,
            excerpt TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS profile_books (
            book_id TEXT PRIMARY KEY,
            saved_at TEXT DEFAULT CURRENT_TIMESTAMP,
            progress_char INTEGER DEFAULT 0,
            total_chars INTEGER DEFAULT 0,
            wpm INTEGER DEFAULT 230
        );
        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT,
            rating INTEGER,
            note TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS shares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT,
            channel TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_reviews_book ON reviews(book_id);
        CREATE INDEX IF NOT EXISTS idx_shares_book ON shares(book_id);
        """)


init_db()

GENRE_RULES = [
    ("Victorian Gothic Epistolary Horror", ["gothic", "vampire", "dracula", "frankenstein", "horror", "ghost"]),
    ("Regency Social Satire & Romance", ["prejudice", "austen", "marriage", "manners", "courtship", "regency"]),
    ("Maritime Obsession & Leviathan Lore", ["sea", "whale", "ship", "voyage", "sailor", "ocean", "maritime"]),
    ("Philosophical Speculative Fiction", ["philosophy", "utopia", "time", "science fiction", "mars", "machine"]),
    ("Edwardian Detective & Deduction", ["detective", "mystery", "crime", "sherlock", "murder", "investigation"]),
    ("Mythic Frontier & Bildungsroman", ["adventure", "quest", "youth", "frontier", "island", "travel"]),
]


def fallback_genre(title: str, subjects: list[str]) -> str:
    hay = f"{title} {' '.join(subjects)}".lower()
    best_genre, best_score = "Literary Micro-Canon & Essays", 0
    for genre, keywords in GENRE_RULES:
        score = sum(1 for keyword in keywords if keyword in hay)
        if score > best_score:
            best_genre, best_score = genre, score
    return best_genre


def clean_gutenberg_text(raw: str) -> str:
    # Gutenberg text editions are normally plain text; this also handles HTML editions.
    raw = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw)
    raw = re.sub(r"(?is)<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?is)</(p|div|h[1-6]|tr)>\s*<", "\n<", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    raw = html.unescape(raw).replace("\r\n", "\n").replace("\r", "\n")
    raw = re.sub(r"[ \t]+", " ", raw)
    raw = re.sub(r"\n[ \t]+", "\n", raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw)
    return raw.strip()


def upsert_book(conn: sqlite3.Connection, item: dict):
    conn.execute("""
        INSERT INTO books
        (id, source, title, author, cover_url, text_url, subjects_json, genre, downloads, excerpt)
        VALUES (:id, :source, :title, :author, :cover_url, :text_url, :subjects_json, :genre, :downloads, :excerpt)
        ON CONFLICT(id) DO UPDATE SET
            cover_url = COALESCE(NULLIF(excluded.cover_url, ''), books.cover_url),
            text_url = COALESCE(NULLIF(excluded.text_url, ''), books.text_url),
            genre = excluded.genre,
            downloads = MAX(books.downloads, excluded.downloads)
    """, item)


async def fetch_catalog_page(page: int = 1, query: str = "", sort: str = "popular") -> list[dict]:
    page = max(1, min(int(page), 100))
    query = query.strip()
    cache_key = (page, query.lower(), sort)
    cached = CATALOG_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < CATALOG_TTL:
        return cached[1]

    items: list[dict] = []
    timeout = httpx.Timeout(12.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                 headers={"User-Agent": "WhitePage/2.0 (book catalogue)"}) as client:
        try:
            params = {"page": page}
            if query:
                params["search"] = query
            if sort == "popular":
                params["sort"] = "popular"
            response = await client.get("https://gutendex.com/books", params=params)
            response.raise_for_status()
            for book in response.json().get("results", []):
                formats = book.get("formats", {})
                text_url = (
                    formats.get("text/plain; charset=utf-8")
                    or formats.get("text/plain; charset=us-ascii")
                    or formats.get("text/plain")
                    or formats.get("text/html; charset=utf-8")
                    or formats.get("text/html")
                    or ""
                )
                authors = ", ".join(a.get("name", "Unknown") for a in book.get("authors", [])) or "Unknown"
                subjects = (book.get("subjects", []) + book.get("bookshelves", []))[:10]
                items.append({
                    "id": f"gutenberg:{book['id']}",
                    "source": "Project Gutenberg",
                    "title": book.get("title") or "Untitled",
                    "author": authors,
                    "cover_url": formats.get("image/jpeg") or "",
                    "text_url": text_url,
                    "subjects_json": json.dumps(subjects),
                    "genre": fallback_genre(book.get("title", ""), subjects),
                    "downloads": int(book.get("download_count") or 0),
                    "excerpt": ", ".join(subjects[:3]) or "Public-domain edition",
                })
        except (httpx.HTTPError, ValueError, KeyError) as error:
            print(f"Gutendex catalogue error: {error}")

        # Open Library search results are metadata, not guaranteed readable editions.
        if query:
            try:
                response = await client.get(
                    "https://openlibrary.org/search.json",
                    params={"q": query, "page": page, "limit": 8},
                )
                response.raise_for_status()
                for doc in response.json().get("docs", []):
                    key = doc.get("key")
                    if not key:
                        continue
                    cover_id = doc.get("cover_i")
                    authors_list = doc.get("author_name") or ["Unknown"]
                    authors = ", ".join(authors_list[:2])
                    subjects = (doc.get("subject") or [])[:8]
                    items.append({
                        "id": f"openlibrary:{key}",
                        "source": "Open Library",
                        "title": doc.get("title") or "Untitled",
                        "author": authors,
                        "cover_url": f"https://covers.openlibrary.org/b/id/{cover_id}-M.jpg" if cover_id else "",
                        "text_url": "",
                        "subjects_json": json.dumps(subjects),
                        "genre": fallback_genre(doc.get("title", ""), subjects),
                        "downloads": int(doc.get("edition_count") or 0),
                        "excerpt": "Catalogue entry; full text may not be available",
                    })
            except (httpx.HTTPError, ValueError) as error:
                print(f"Open Library search error: {error}")

    # Deduplicate by stable ID while preserving order.
    unique = {item["id"]: item for item in items}
    items = list(unique.values())
    with get_db() as conn:
        for item in items:
            upsert_book(conn, item)
    CATALOG_CACHE[cache_key] = (time.monotonic(), items)
    return items


@app.get("/api/health")
def health():
    return {"ok": True, "service": "WhitePage"}


@app.get("/api/feed")
async def api_feed(tab: str = "recommended", page: int = Query(1, ge=1), q: str = ""):
    if tab not in {"recommended", "try_new", "fan_favourites", "search"}:
        tab = "recommended"
    if tab == "search" and q.strip():
        books = await fetch_catalog_page(page=page, query=q.strip())
        return {"items": books, "page": page}

    fetch_page = page + 3 if tab == "try_new" else page
    fetched = await fetch_catalog_page(page=fetch_page, query="")
    with get_db() as conn:
        saved_rows = conn.execute("""
            SELECT b.genre, COALESCE(AVG(r.rating), 3) AS rating
            FROM profile_books p
            JOIN books b ON b.id = p.book_id
            LEFT JOIN reviews r ON r.book_id = p.book_id
            GROUP BY b.id
        """).fetchall()
        shared_genres = conn.execute("""
            SELECT DISTINCT b.genre FROM shares s
            JOIN books b ON b.id = s.book_id
        """).fetchall()

    preferred = {}
    for row in saved_rows:
        preferred[row["genre"]] = max(preferred.get(row["genre"], 0), float(row["rating"]))
    for row in shared_genres:
        preferred[row["genre"]] = preferred.get(row["genre"], 0) + 2

    if tab == "recommended" and preferred:
        fetched.sort(key=lambda book: preferred.get(book["genre"], 0), reverse=True)
    elif tab == "try_new":
        fresh = [book for book in fetched if book["genre"] not in preferred]
        fetched = fresh or fetched
    elif tab == "fan_favourites":
        fetched.sort(key=lambda book: book["downloads"], reverse=True)
    return {"items": fetched, "page": page}


class SaveReq(BaseModel):
    book_id: str = Field(min_length=1, max_length=300)


@app.post("/api/profile/save")
def save_book(req: SaveReq):
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM books WHERE id = ?", (req.book_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Book not found in catalogue")
        conn.execute("INSERT OR IGNORE INTO profile_books (book_id) VALUES (?)", (req.book_id,))
    return {"ok": True}


class ReviewReq(BaseModel):
    book_id: str = Field(min_length=1, max_length=300)
    rating: int = Field(ge=1, le=5)
    note: str = Field(default="", max_length=2000)


@app.post("/api/reviews")
def add_review(req: ReviewReq):
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM books WHERE id = ?", (req.book_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Book not found in catalogue")
        conn.execute("INSERT INTO reviews (book_id, rating, note) VALUES (?, ?, ?)",
                     (req.book_id, req.rating, req.note.strip()))
        conn.execute("INSERT OR IGNORE INTO profile_books (book_id) VALUES (?)", (req.book_id,))
    return {"ok": True}


class ShareReq(BaseModel):
    book_id: str = Field(min_length=1, max_length=300)
    channel: str = Field(default="Link Copied", max_length=100)


@app.post("/api/shares")
def add_share(req: ShareReq):
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM books WHERE id = ?", (req.book_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Book not found in catalogue")
        conn.execute("INSERT INTO shares (book_id, channel) VALUES (?, ?)", (req.book_id, req.channel))
    return {"ok": True}


class ProgressReq(BaseModel):
    book_id: str = Field(min_length=1, max_length=300)
    progress_char: int = Field(ge=0)
    total_chars: int = Field(ge=0)
    wpm: int = Field(default=230, ge=50, le=1500)


@app.post("/api/progress")
def save_progress(req: ProgressReq):
    progress = min(req.progress_char, req.total_chars) if req.total_chars else 0
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM books WHERE id = ?", (req.book_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Book not found in catalogue")
        conn.execute("""
            INSERT INTO profile_books (book_id, progress_char, total_chars, wpm)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(book_id) DO UPDATE SET
                progress_char = excluded.progress_char,
                total_chars = excluded.total_chars,
                wpm = excluded.wpm
        """, (req.book_id, progress, req.total_chars, req.wpm))
    return {"ok": True}


@app.get("/api/profile")
def get_profile():
    with get_db() as conn:
        books = [dict(row) for row in conn.execute("""
            SELECT b.*, p.saved_at, p.progress_char, p.total_chars, p.wpm
            FROM profile_books p JOIN books b ON b.id = p.book_id
            ORDER BY p.saved_at DESC
        """).fetchall()]
        reviews = [dict(row) for row in conn.execute("""
            SELECT r.*, b.title FROM reviews r
            JOIN books b ON b.id = r.book_id
            ORDER BY r.created_at DESC
        """).fetchall()]
        shares_count = conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0]
    return {"books": books, "reviews": reviews, "shares_count": shares_count}


@app.get("/api/book/{book_id:path}/text")
async def get_book_text(book_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        progress = conn.execute("SELECT * FROM profile_books WHERE book_id = ?", (book_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Book not found")

    book = dict(row)
    content = ""
    source_error = None
    if book.get("text_url"):
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(35.0, connect=8.0),
                follow_redirects=True,
                headers={"User-Agent": "WhitePage/2.0 (personal reading app)"},
            ) as client:
                response = await client.get(book["text_url"])
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").lower()
                if "pdf" in content_type or book["text_url"].lower().endswith(".pdf"):
                    source_error = "This edition is a PDF, which this text reader does not currently display."
                else:
                    content = clean_gutenberg_text(response.text)
                    if len(content) < 100:
                        content = ""
        except httpx.HTTPError as error:
            source_error = str(error)
            print(f"Book download failed for {book_id}: {error}")

    if not content:
        return {
            "available": False,
            "book": book,
            "error": "The catalogue entry does not currently provide readable full text. You are online; this edition may simply be metadata-only or access-restricted.",
            "detail": source_error,
            "progress_char": progress["progress_char"] if progress else 0,
            "wpm": progress["wpm"] if progress else 230,
        }

    return {
        "available": True,
        "book": book,
        "text": content[:2_000_000],
        "progress_char": progress["progress_char"] if progress else 0,
        "wpm": progress["wpm"] if progress else 230,
    }


HTML_PAGE = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>WhitePage</title>
<style>
:root{color-scheme:light;--bg:#f5f5f2;--surface:#fff;--surface2:#f0f0ec;--ink:#20221f;--muted:#777b73;--line:rgba(32,34,31,.09);--accent:#315c4b;--accentStrong:#244638;--accentSoft:#e6eee9;--readerBg:#fbfaf5;--shadow:0 12px 34px rgba(25,35,28,.07)}
body.night{color-scheme:dark;--bg:#111512;--surface:#191f1b;--surface2:#222a24;--ink:#edf1eb;--muted:#a2aaa1;--line:rgba(255,255,255,.09);--accent:#a6c9b2;--accentStrong:#c1ddca;--accentSoft:#26382d;--readerBg:#171d19;--shadow:0 16px 40px rgba(0,0,0,.22)}
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;transition:background .25s,color .25s}button,input,select{font:inherit}button{border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:11px;padding:9px 14px;cursor:pointer;transition:background .18s,border-color .18s,transform .18s}button:hover{border-color:var(--accent);transform:translateY(-1px)}button:disabled{opacity:.45;cursor:not-allowed;transform:none}button.active,.primary{background:var(--accent);color:white;border-color:var(--accent)}body.night button.active,body.night .primary{color:#142019}button:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid color-mix(in srgb,var(--accent) 30%,transparent);outline-offset:2px}
header{position:sticky;top:0;z-index:20;display:flex;align-items:center;justify-content:space-between;gap:18px;padding:15px clamp(16px,4vw,56px);background:color-mix(in srgb,var(--surface) 91%,transparent);backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}.brand{display:flex;align-items:center;gap:10px;font-weight:850;font-size:1.25rem;letter-spacing:-.055em;white-space:nowrap}.brand-mark{width:32px;height:32px;border-radius:10px;display:grid;place-items:center;background:var(--accent);color:white;font-family:Georgia,serif;font-size:1.15rem}nav{display:flex;gap:5px;align-items:center;flex-wrap:wrap}nav button{border-color:transparent;background:transparent;color:var(--muted);font-size:.88rem;padding:9px 12px}nav button.active{background:var(--accentSoft);color:var(--accentStrong)}.header-actions{display:flex;gap:8px;align-items:center}select,input{border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:11px;padding:10px 12px}
.shell-wrap{display:flex;justify-content:center;padding:34px clamp(16px,4vw,56px) 60px}.shell{width:min(100%,1440px);max-width:100%}.intro{display:flex;justify-content:space-between;align-items:end;gap:20px;margin:8px 0 26px}.eyebrow{color:var(--accent);text-transform:uppercase;letter-spacing:.16em;font-size:.7rem;font-weight:800;margin:0 0 9px}h1{font-size:clamp(2rem,4vw,3.2rem);letter-spacing:-.065em;line-height:1.02;margin:0;font-weight:780}.intro-copy{color:var(--muted);margin:10px 0 0;max-width:520px;line-height:1.6}.search-bar{display:flex;gap:9px;max-width:560px;margin:0 0 28px}.search-bar input{flex:1;min-width:0;cursor:text;padding:13px 15px}.search-bar button{padding-inline:19px}.section-heading{display:flex;align-items:center;justify-content:space-between;margin:0 0 15px}.section-heading h2{margin:0;font-size:1.05rem;letter-spacing:-.025em}.section-heading span{color:var(--muted);font-size:.82rem}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(185px,1fr));gap:24px 19px}.card{min-width:0;background:var(--surface);border:1px solid var(--line);border-radius:17px;padding:10px;box-shadow:0 2px 8px rgba(20,30,22,.025);transition:transform .22s,box-shadow .22s,border-color .22s;animation:cardIn .35s both}.card:hover{transform:translateY(-5px);box-shadow:var(--shadow);border-color:color-mix(in srgb,var(--accent) 30%,var(--line))}@keyframes cardIn{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:translateY(0)}}.cover-wrap{aspect-ratio:2/2.85;width:100%;border-radius:11px;overflow:hidden;background:linear-gradient(145deg,#d9e3dc,#879b8e);position:relative}.cover-wrap img{width:100%;height:100%;object-fit:cover;display:block}.cover-placeholder{height:100%;display:grid;place-items:center;color:#244638;font:bold 3rem Georgia,serif}.genre-pill{margin-top:12px;display:inline-flex;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:.66rem;font-weight:750;letter-spacing:.025em;color:var(--accentStrong);background:var(--accentSoft);padding:5px 8px;border-radius:7px}.title{font-weight:760;font-size:.94rem;margin:9px 2px 4px;line-height:1.3;letter-spacing:-.02em}.author{color:var(--muted);font-size:.79rem;margin:0 2px;line-height:1.4;min-height:2.2em}.card-actions{display:flex;gap:6px;margin:12px 0 1px;flex-wrap:wrap}.card-actions button{flex:1;padding:7px 8px;font-size:.75rem}.pager{display:flex;justify-content:center;align-items:center;gap:14px;margin:34px 0 5px;color:var(--muted);font-size:.88rem}.status{color:var(--muted);padding:35px 10px;text-align:center;grid-column:1/-1}.status strong{display:block;color:var(--ink);font-size:1rem;margin-bottom:5px}.skeleton{min-height:330px;border-radius:17px;background:linear-gradient(100deg,var(--surface2) 25%,var(--surface) 38%,var(--surface2) 52%);background-size:200% 100%;animation:shimmer 1.2s infinite}@keyframes shimmer{to{background-position-x:-200%}}
.reader-modal{position:fixed;inset:0;background:rgba(10,15,12,.72);backdrop-filter:blur(8px);display:none;align-items:center;justify-content:center;z-index:50;padding:18px}.reader-modal.open{display:flex;animation:fadeIn .2s}@keyframes fadeIn{from{opacity:0}to{opacity:1}}.reader-box{width:min(900px,100%);height:min(820px,94vh);display:flex;flex-direction:column;background:var(--readerBg);color:var(--ink);border:1px solid var(--line);border-radius:20px;overflow:hidden;box-shadow:0 30px 90px rgba(0,0,0,.3);animation:readerIn .25s}@keyframes readerIn{from{opacity:0;transform:translateY(12px) scale(.985)}to{opacity:1;transform:translateY(0) scale(1)}}.reader-top{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;padding:14px 18px;background:var(--surface);border-bottom:1px solid var(--line)}.reader-top strong{font-size:1rem;letter-spacing:-.02em}.reader-controls{display:flex;gap:6px;align-items:center;flex-wrap:wrap}.reader-controls select,.reader-controls button{padding:8px 10px;font-size:.8rem}.page-stage{flex:1;padding:clamp(24px,6vw,66px);overflow-y:auto;line-height:1.9;font-size:19px;max-width:780px;width:100%;margin:0 auto;white-space:pre-wrap;overflow-wrap:anywhere;transition:background .2s}.telemetry{display:flex;flex-wrap:wrap;gap:12px;justify-content:space-between;padding:12px 18px;font-size:.8rem;color:var(--muted);background:var(--surface);border-top:1px solid var(--line)}
.drawer{position:fixed;right:0;top:0;bottom:0;width:min(440px,95vw);background:var(--surface);z-index:40;padding:24px;overflow-y:auto;transform:translateX(105%);transition:transform .3s cubic-bezier(.2,.8,.2,1);box-shadow:-18px 0 50px rgba(0,0,0,.18);border-left:1px solid var(--line)}.drawer.open{transform:translateX(0)}.drawer h3{font-size:1.35rem;letter-spacing:-.04em}.drawer-section{border-top:1px solid var(--line);padding:17px 0}.drawer-book{display:flex;justify-content:space-between;gap:12px;padding:10px 0;border-bottom:1px solid var(--line)}.profile-stat{background:var(--surface2);border:1px solid var(--line);padding:14px;border-radius:13px}.profile-stat strong{font-size:1.35rem}.profile-stat small{display:block;color:var(--muted);margin-top:3px}
@media(max-width:900px){header{flex-wrap:wrap}nav{order:3;width:100%;overflow-x:auto;flex-wrap:nowrap}nav button{white-space:nowrap}.intro{align-items:start;flex-direction:column}}@media(max-width:560px){.shell-wrap{padding-top:24px}.grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:14px 11px}.card{padding:7px;border-radius:13px}.card-actions button{padding:7px 5px}.header-actions{margin-left:auto}#deviceFrame{display:none}.reader-top{align-items:flex-start}.reader-controls{width:100%}}
</style>
</head>
<body>
<header>
  <div class="brand"><span class="brand-mark">W</span>WhitePage</div>
  <nav id="tabs">
    <button data-tab="recommended" class="active">Recommended</button>
    <button data-tab="try_new">Try something new</button>
    <button data-tab="fan_favourites">Fan favourites</button>
    <button data-tab="search">Search</button>
  </nav>
  <div class="header-actions">
    <select id="deviceFrame" title="Viewport frame"><option value="auto">Auto</option><option value="laptop">Laptop</option><option value="tablet">Tablet</option><option value="phone">Phone</option></select>
    <button id="themeBtn">Night Mode</button><button id="profileBtn">Profile</button>
  </div>
</header>
<div class="shell-wrap"><main class="shell" id="shell">
  <section class="intro"><div><p class="eyebrow">A quieter corner of the internet</p><h1>Find your next<br>great read.</h1><p class="intro-copy">Explore timeless stories, discover new favourites, and keep your reading life in one place.</p></div></section>
  <div class="search-bar"><input id="searchInput" placeholder="Search titles, authors, or subjects..." aria-label="Search books"><button id="searchBtn" class="primary">Search</button></div>
  <div class="section-heading"><h2 id="feedHeading">Picked for you</h2><span id="resultCount"></span></div>
  <div class="grid" id="grid"></div>
  <div class="pager"><button id="prevPage">Previous</button><span id="pageLabel">Page 1</span><button id="nextPage">Next</button></div>
</main></div>
<aside class="drawer" id="drawer"><div style="display:flex;justify-content:space-between;align-items:center"><h3>Your Profile</h3><button id="closeDrawer">Close</button></div><div id="profileContent"></div></aside>
<div class="reader-modal" id="readerModal"><div class="reader-box">
  <div class="reader-top"><strong id="readerTitle">Reader</strong><div class="reader-controls">
    <select id="fontFamily"><option value="Georgia,serif">Georgia</option><option value="'Palatino Linotype',serif">Palatino</option><option value="system-ui,sans-serif">Sans</option></select>
    <select id="fontSize"><option value="17px">17px</option><option value="19px" selected>19px</option><option value="22px">22px</option></select>
    <select id="bgPreset"><option value="default">Day / Night Default</option><option value="#f5ecd7">Warm Parchment</option><option value="#ebe3d5">Sepia</option><option value="#1b2230">Midnight Ink</option></select>
    <button id="prevFlip">Prev Page</button><button id="nextFlip">Next Page</button><button id="closeReader">Exit</button>
  </div></div>
  <div class="page-stage" id="pageStage"></div>
  <div class="telemetry"><span id="pctLabel">0% done</span><span id="pagesLeftLabel">0 pages left</span><span id="timeLeftLabel">0 min left</span></div>
</div></div>
<script>
let currentTab='recommended',currentPage=1,currentBooks=[];
let readerState={bookId:'',text:'',pos:0,pageChars:1600,wpm:230};
let progressTimer=null,feedRequest=0;
const FRAMES={auto:['100%','auto'],laptop:['1280px','820px'],tablet:['820px','1080px'],phone:['390px','844px']};
document.getElementById('deviceFrame').onchange=e=>{const [w,h]=FRAMES[e.target.value];document.documentElement.style.setProperty('--frame-w',w);document.documentElement.style.setProperty('--frame-h',h)};
document.getElementById('themeBtn').onclick=()=>{document.body.classList.toggle('night');document.getElementById('themeBtn').textContent=document.body.classList.contains('night')?'Day Mode':'Night Mode'};
document.querySelectorAll('#tabs button').forEach(btn=>btn.onclick=()=>{document.querySelectorAll('#tabs button').forEach(b=>b.classList.remove('active'));btn.classList.add('active');currentTab=btn.dataset.tab;currentPage=1;loadFeed()});
document.getElementById('searchInput').addEventListener('keydown',e=>{if(e.key==='Enter')document.getElementById('searchBtn').click()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){document.getElementById('readerModal').classList.remove('open');document.getElementById('drawer').classList.remove('open')}if(document.getElementById('readerModal').classList.contains('open')&&e.key==='ArrowRight')document.getElementById('nextFlip').click();if(document.getElementById('readerModal').classList.contains('open')&&e.key==='ArrowLeft')document.getElementById('prevFlip').click()});
document.getElementById('searchBtn').onclick=()=>{currentTab='search';document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('active',b.dataset.tab==='search'));currentPage=1;loadFeed()};
document.getElementById('prevPage').onclick=()=>{if(currentPage>1){currentPage--;loadFeed()}};
document.getElementById('nextPage').onclick=()=>{currentPage++;loadFeed()};
function escapeHtml(value){return String(value??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]))}
async function loadFeed(){const requestId=++feedRequest,q=document.getElementById('searchInput').value.trim(),grid=document.getElementById('grid');const headings={recommended:'Picked for you',try_new:'A little outside your usual',fan_favourites:'Reader favourites',search:'Search results'};document.getElementById('feedHeading').textContent=headings[currentTab]||'Explore';grid.innerHTML=Array.from({length:10},()=>'<div class="skeleton"></div>').join('');document.getElementById('resultCount').textContent='Loading…';try{const res=await fetch(`/api/feed?tab=${encodeURIComponent(currentTab)}&page=${currentPage}&q=${encodeURIComponent(q)}`);if(!res.ok)throw new Error(`Request failed (${res.status})`);const data=await res.json();if(requestId!==feedRequest)return;currentBooks=data.items||[];document.getElementById('pageLabel').textContent=`Page ${currentPage}`;document.getElementById('prevPage').disabled=currentPage<=1;renderGrid()}catch(err){if(requestId!==feedRequest)return;grid.innerHTML=`<div class="status"><strong>Couldn’t load the catalogue</strong>${escapeHtml(err.message||'Check your connection and try again.')}<br><button style="margin-top:14px" onclick="loadFeed()">Try again</button></div>`;document.getElementById('resultCount').textContent=''}}
function renderGrid(){const grid=document.getElementById('grid');document.getElementById('resultCount').textContent=`${currentBooks.length} books`;if(!currentBooks.length){grid.innerHTML='<div class="status"><strong>No books found</strong>Try a different title, author, or subject.</div>';return}grid.innerHTML=currentBooks.map((b,i)=>`<article class="card" style="animation-delay:${Math.min(i,10)*35}ms"><div class="cover-wrap">${b.cover_url?`<img src="${escapeHtml(b.cover_url)}" alt="${escapeHtml(b.title)} cover" loading="lazy" decoding="async" onerror="this.remove()">`:`<div class="cover-placeholder">${escapeHtml((b.title||'W').slice(0,1))}</div>`}</div><span class="genre-pill" title="${escapeHtml(b.genre||'')}">${escapeHtml(b.genre||'Literature')}</span><div class="title">${escapeHtml(b.title||'Untitled')}</div><div class="author">${escapeHtml(b.author||'Unknown author')}</div><div class="card-actions"><button class="primary" onclick="openReaderByIndex(${i})">Read</button><button onclick="saveBookByIndex(${i})">＋ Save</button><button onclick="reviewBookByIndex(${i})">Review</button><button onclick="shareBookByIndex(${i})">Share</button></div><small style="color:var(--muted)">${escapeHtml(b.source||'')}</small></article>`).join('')}
function openReaderByIndex(i){const b=currentBooks[i];if(b)openReader(b.id)}function saveBookByIndex(i){const b=currentBooks[i];if(b)saveBook(b.id)}function reviewBookByIndex(i){const b=currentBooks[i];if(b)reviewBook(b.id)}function shareBookByIndex(i){const b=currentBooks[i];if(b)shareBook(b.id)}
async function postJSON(url,payload){const response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});if(!response.ok){let message=`Request failed (${response.status})`;try{const body=await response.json();message=body.detail||message}catch{}throw new Error(message)}return response.json()}
async function saveBook(bookId){try{await postJSON('/api/profile/save',{book_id:bookId});alert('Saved to your profile.')}catch(error){alert(error.message)}}
async function reviewBook(bookId){const raw=prompt('Rating (1–5):','5');if(raw===null)return;const rating=Math.max(1,Math.min(5,Math.round(Number(raw)||5)));const note=prompt('Short review note:','')||'';try{await postJSON('/api/reviews',{book_id:bookId,rating,note});alert('Review saved.')}catch(error){alert(error.message)}}
async function shareBook(bookId){try{await postJSON('/api/shares',{book_id:bookId,channel:'WhitePage Share'});const link=window.location.origin+'/?book='+encodeURIComponent(bookId);if(navigator.clipboard?.writeText){await navigator.clipboard.writeText(link);alert('Share recorded and link copied.')}else{prompt('Copy this link:',link)}}catch(error){alert(error.message)}}
async function openReader(bookId){const modal=document.getElementById('readerModal'),stage=document.getElementById('pageStage');modal.classList.add('open');document.getElementById('readerTitle').textContent='Opening book…';stage.style.textAlign='left';stage.style.opacity='.55';stage.textContent='Loading your book from the catalogue…';try{const response=await fetch(`/api/book/${encodeURIComponent(bookId)}/text`);if(!response.ok){let detail='Unable to load this book.';try{detail=(await response.json()).detail||detail}catch{}throw new Error(detail)}const data=await response.json();if(!data.available)throw new Error(data.error||'Full text is not available for this edition.');readerState={bookId,text:data.text,pos:Math.min(data.progress_char||0,data.text.length),pageChars:1600,wpm:data.wpm||230};document.getElementById('readerTitle').textContent=data.book.title;stage.style.opacity='1';renderReaderPage('')}catch(error){document.getElementById('readerTitle').textContent='Book unavailable';stage.style.opacity='1';stage.style.textAlign='center';stage.textContent=error.message}}
function updateReaderStats(){const total=readerState.text.length,pct=Math.min(100,Math.round(readerState.pos/Math.max(1,total)*100)),charsLeft=Math.max(0,total-readerState.pos),pagesLeft=Math.ceil(charsLeft/readerState.pageChars),minsLeft=Math.ceil((charsLeft/5)/readerState.wpm);document.getElementById('pctLabel').textContent=`${pct}% completed`;document.getElementById('pagesLeftLabel').textContent=`${pagesLeft} pages left`;document.getElementById('timeLeftLabel').textContent=`${minsLeft} min left`}
function saveReadingProgress(){clearTimeout(progressTimer);progressTimer=setTimeout(async()=>{try{await postJSON('/api/progress',{book_id:readerState.bookId,progress_char:readerState.pos,total_chars:readerState.text.length,wpm:readerState.wpm})}catch(error){console.error('Progress saving failed:',error)}},400)}
function renderReaderPage(direction=''){const stage=document.getElementById('pageStage');if(!readerState.text)return;const slice=readerState.text.slice(readerState.pos,readerState.pos+readerState.pageChars);stage.style.fontFamily=document.getElementById('fontFamily').value;stage.style.fontSize=document.getElementById('fontSize').value;const preset=document.getElementById('bgPreset').value;stage.style.background=preset==='default'?'var(--readerBg)':preset;stage.style.color=(preset==='#1b2230')?'#f1f2f5':'';stage.textContent=slice;stage.scrollTop=0;stage.animate([{opacity:0,transform:`translateX(${direction==='next'?'22px':direction==='prev'?'-22px':'0'})`},{opacity:1,transform:'translateX(0)'}],{duration:240,easing:'cubic-bezier(.2,.8,.2,1)'});updateReaderStats();saveReadingProgress()}
document.getElementById('nextFlip').onclick=()=>{if(readerState.pos+readerState.pageChars<readerState.text.length){readerState.pos+=readerState.pageChars;renderReaderPage('next')}else{readerState.pos=readerState.text.length;renderReaderPage('next')}};
document.getElementById('prevFlip').onclick=()=>{if(readerState.pos>0){readerState.pos=Math.max(0,readerState.pos-readerState.pageChars);renderReaderPage('prev')}};
document.getElementById('fontFamily').onchange=()=>renderReaderPage();document.getElementById('fontSize').onchange=()=>renderReaderPage();document.getElementById('bgPreset').onchange=()=>renderReaderPage();
document.getElementById('closeReader').onclick=()=>{document.getElementById('readerModal').classList.remove('open');clearTimeout(progressTimer);if(readerState.text)saveReadingProgress()};
document.getElementById('profileBtn').onclick=async()=>{const drawer=document.getElementById('drawer'),content=document.getElementById('profileContent');drawer.classList.add('open');content.innerHTML='<div class="status"><strong>Loading your library…</strong></div>';try{const response=await fetch('/api/profile');if(!response.ok)throw new Error('Could not load profile.');const p=await response.json();const books=p.books||[],reviews=p.reviews||[],completed=books.filter(b=>b.total_chars>0&&b.progress_char>=b.total_chars).length,totalChars=books.reduce((sum,b)=>sum+(b.progress_char||0),0);content.innerHTML=`<div class="profile-stat" style="margin:20px 0"><strong>${books.length}</strong><small>Books in your library</small></div><div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:25px"><div class="profile-stat"><strong>${completed}</strong><small>Completed books</small></div><div class="profile-stat"><strong>${reviews.length}</strong><small>Reviews written</small></div><div class="profile-stat"><strong>${p.shares_count||0}</strong><small>Books shared</small></div><div class="profile-stat"><strong>${totalChars.toLocaleString()}</strong><small>Characters read</small></div></div><h4>Your Library</h4>${books.length?books.map(b=>{const percent=b.total_chars?Math.min(100,Math.round(b.progress_char/b.total_chars*100)):0;return `<div class="drawer-section"><strong>${escapeHtml(b.title)}</strong><p class="author">${escapeHtml(b.author)}</p><div style="background:var(--surface2);height:5px;border-radius:10px;margin:12px 0"><div style="background:var(--accent);height:5px;width:${percent}%;border-radius:10px"></div></div><small>${percent}% completed</small><button style="display:block;margin-top:10px" onclick='openReader(${JSON.stringify(b.id).replace(/</g, "\\u003c")})'>Continue reading</button></div>`}).join(''):'<p class="author">Your library is empty. Save a book to get started.</p>'}<h4 style="margin-top:28px">Your Reviews</h4>${reviews.length?reviews.map(r=>{const rating=Math.max(0,Math.min(5,Number(r.rating)||0));return `<div class="drawer-section"><strong>${escapeHtml(r.title)}</strong><p style="color:var(--accent)">${'★'.repeat(rating)}${'☆'.repeat(5-rating)}</p><p class="author">${escapeHtml(r.note)}</p></div>`}).join(''):'<p class="author">No reviews yet.</p>'}`}catch(error){content.textContent=error.message}};
document.getElementById('closeDrawer').onclick=()=>document.getElementById('drawer').classList.remove('open');
loadFeed();
</script>
</body></html>'''


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PAGE


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000, reload=False)
