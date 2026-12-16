"""Knowledge: turn uploads (PDF, DOCX, text) and web pages into chunks, and search them with their source.

search() is hybrid: meaning (embeddings) and keywords (BM25), merged with reciprocal rank fusion.
Meaning finds paraphrases ("refund time" -> "money back in 7 days"); keywords keep exact terms,
names and numbers precise. If the embedding model is unavailable, keyword search still works.
"""
import io
import ipaddress
import math
import re
import socket
from collections import Counter
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

import numpy as np

from app import embeddings as E
from app.db import utcnow
from app.models import KnowledgeChunk, KnowledgeCollection, KnowledgeSource

UPLOAD_TYPES = (".pdf", ".docx", ".txt", ".md", ".csv", ".html", ".htm")
MAX_BYTES = 20_000_000
# Measured with bge-small on our test set: right answers score 0.56-0.79, unrelated questions under 0.50.
MIN_SIMILARITY = 0.52  # close enough in meaning on its own
MIN_WITH_KEYWORDS = 0.45  # a weaker meaning match still counts if keywords match too
KEYWORD_WEIGHT = 0.5  # meaning leads; keywords break ties and keep exact terms (DLT, 429, names) on top
RRF_K = 60
STOP = set("the a an and or of to in on for is are was were be by with at as it this that from not you your our "
           "we they can will what how when who which why where do does did my me there any about".split())


# ---------- text ----------

class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.title, self._skip, self._in_title = [], "", 0, False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "nav", "footer"):
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "nav", "footer") and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    p = _HTMLText()
    p.feed(html)
    text = re.sub(r"[ \t]+", " ", "".join(p.parts))
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return p.title.strip(), text


def chunk(text: str, size: int = 1200, overlap: int = 150) -> list[str]:
    """Split on paragraphs into pieces of about `size` characters."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        while len(p) > size:  # very long paragraph
            chunks.append(p[:size])
            p = p[size - overlap:]
        if len(cur) + len(p) + 2 > size and cur:
            chunks.append(cur)
            cur = cur[-overlap:] + "\n\n" + p if overlap else p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return chunks


def read_file(name: str, data: bytes) -> list[tuple[int | None, str]]:
    """Text of an uploaded file as (page, text) pieces. Raises ValueError if it has no readable text."""
    low = name.lower()
    if low.endswith(".pdf"):
        from pypdf import PdfReader
        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                reader.decrypt("")
            pages = [(i, (p.extract_text() or "").strip()) for i, p in enumerate(reader.pages, 1)]
        except Exception as e:
            raise ValueError(f"Cannot read this PDF ({type(e).__name__})")
        pages = [(i, t) for i, t in pages if t]
        if not pages:
            raise ValueError("No text found in this PDF (is it a scanned image?)")
        return pages
    if low.endswith(".docx"):
        import docx
        try:
            d = docx.Document(io.BytesIO(data))
        except Exception as e:
            raise ValueError(f"Cannot read this Word file ({type(e).__name__})")
        parts = [p.text for p in d.paragraphs if p.text.strip()]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
        text = "\n\n".join(parts)
    else:
        text = data.decode("utf-8", errors="replace")
        if low.endswith((".html", ".htm")):
            text = html_to_text(text)[1]
    if not text.strip():
        raise ValueError("The file has no text")
    return [(None, text)]


# ---------- fetching a URL safely ----------

def resolve_ips(host: str) -> list[str]:
    return [i[4][0] for i in socket.getaddrinfo(host, None)]


def check_public_url(url: str):
    """Only fetch public http(s) pages: never the app's own network (localhost, 10.x, 192.168.x...)."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("Only http and https links can be added")
    try:
        ips = resolve_ips(u.hostname)
    except OSError:
        raise ValueError(f"Cannot find {u.hostname}")
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast:
            raise ValueError("That address is inside a private network and cannot be fetched")


def fetch_url(url: str, transport: httpx.BaseTransport | None = None) -> tuple[str, str]:
    """Returns (title, text). Follows at most 3 redirects, checking each one."""
    with httpx.Client(timeout=20, transport=transport, follow_redirects=False,
                      headers={"User-Agent": "csm-engine-knowledge/0.1"}) as client:
        for _ in range(4):
            check_public_url(url)
            r = client.get(url)
            if r.is_redirect:
                url = urljoin(url, r.headers["location"])
                continue
            r.raise_for_status()
            if len(r.content) > MAX_BYTES:
                raise ValueError("Page is too large")
            ctype = r.headers.get("content-type", "")
            if "html" in ctype:
                title, text = html_to_text(r.text)
                return title or url, text
            if ctype.startswith("text/") or "json" in ctype:
                return url, r.text
            raise ValueError(f"Cannot read this type of page ({ctype or 'unknown'})")
    raise ValueError("Too many redirects")


# ---------- storing ----------

def own_collection(db: Session, owner_id: int, collection_id: int) -> KnowledgeCollection | None:
    c = db.get(KnowledgeCollection, collection_id)
    return c if c and c.owner_id == owner_id else None


def store_source(db: Session, collection_id: int, kind: str, title: str, uri: str, text,
                 source: KnowledgeSource | None = None) -> KnowledgeSource:
    """text: a string, or a list of (page, text) pieces."""
    pieces = [(None, text)] if isinstance(text, str) else text
    reuse: dict[str, bytes] = {}  # on refresh, text that did not change keeps its vector (no re-embedding)
    if source is None:
        source = KnowledgeSource(collection_id=collection_id, kind=kind, title=title[:300], uri=uri[:1000])
        db.add(source)
        db.flush()
    else:
        for old in db.scalars(select(KnowledgeChunk).where(KnowledgeChunk.source_id == source.id)):
            if old.embedding and source.title == title[:300]:
                reuse[old.text] = old.embedding
            db.delete(old)
        source.title, source.error = title[:300], ""
    source.fetched_at = utcnow()
    rows = [KnowledgeChunk(source_id=source.id, seq=i, page=page, text=piece)
            for i, (page, piece) in enumerate((pg, c) for pg, t in pieces for c in chunk(t))]
    for r in rows:
        r.embedding = reuse.get(r.text)
    embed_chunks([r for r in rows if r.embedding is None], source.title)
    db.add_all(rows)
    db.commit()
    return source


def embed_chunks(rows: list[KnowledgeChunk], title: str) -> bool:
    """Adds meaning vectors. The title is included so a chunk keeps its context."""
    vectors = E.get().passages([f"{title}\n{r.text}" for r in rows]) if rows else []
    if vectors is None:
        return False
    for r, v in zip(rows, vectors):
        r.embedding = E.to_bytes(v)
    return True


def refresh(db: Session, source: KnowledgeSource, transport=None):
    if source.kind != "url":
        raise ValueError("Only links can be refreshed; upload the file again instead")
    try:
        title, text = fetch_url(source.uri, transport)
    except (ValueError, httpx.HTTPError) as e:
        source.error = str(e)
        db.commit()
        raise ValueError(str(e))
    store_source(db, source.collection_id, "url", title, source.uri, text, source)


# ---------- search ----------

def tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1 and w not in STOP]


def _bm25(q: list[str], docs: list[Counter]) -> list[float]:
    if not docs or not q:
        return [0.0] * len(docs)
    avg = sum(sum(d.values()) for d in docs) / len(docs) or 1
    df = Counter(t for d in docs for t in set(d))
    scores = []
    for d in docs:
        length, score = sum(d.values()) or 1, 0.0
        for t in q:
            if d[t]:
                idf = math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * d[t] * 2.2 / (d[t] + 1.2 * (0.25 + 0.75 * length / avg))
        scores.append(score)
    return scores


def search(db: Session, owner_id: int, collection_ids: list[int], query: str, k: int = 5) -> list[dict]:
    """Best-matching chunks from the owner's own collections, with their source."""
    if not collection_ids or not query.strip():
        return []
    rows = db.execute(
        select(KnowledgeChunk, KnowledgeSource)
        .join(KnowledgeSource, KnowledgeChunk.source_id == KnowledgeSource.id)
        .join(KnowledgeCollection, KnowledgeSource.collection_id == KnowledgeCollection.id)
        .where(KnowledgeCollection.owner_id == owner_id, KnowledgeCollection.id.in_(collection_ids))).all()
    if not rows:
        return []

    keyword = _bm25(tokens(query), [Counter(tokens(f"{s.title} {c.text}")) for c, s in rows])
    meaning = [0.0] * len(rows)
    qv = E.query(query)
    if qv is not None:
        missing = [(c, s) for c, s in rows if c.embedding is None]  # e.g. saved while the model was down
        for c, s in missing:
            embed_chunks([c], s.title)
        if missing:
            db.commit()
        qv = qv / (np.linalg.norm(qv) or 1.0)
        meaning = [float(E.from_bytes(c.embedding) @ qv) if c.embedding else 0.0 for c, _ in rows]

    if qv is None:  # model unavailable: keywords only
        candidates = [i for i in range(len(rows)) if keyword[i] > 0]
    else:
        candidates = [i for i in range(len(rows)) if meaning[i] >= MIN_SIMILARITY
                      or (keyword[i] > 0 and meaning[i] >= MIN_WITH_KEYWORDS)]
    rank_kw = {i: r for r, i in enumerate(sorted(candidates, key=lambda i: -keyword[i])) if keyword[i] > 0}
    rank_mn = {i: r for r, i in enumerate(sorted(candidates, key=lambda i: -meaning[i])) if meaning[i] > 0}
    fused = {i: KEYWORD_WEIGHT / (RRF_K + rank_kw[i]) if i in rank_kw else 0.0 for i in candidates}
    for i in rank_mn:
        fused[i] += 1 / (RRF_K + rank_mn[i])
    out = []
    for i in sorted(fused, key=lambda i: -fused[i])[:k]:
        c, s = rows[i]
        out.append({"text": c.text, "source_title": s.title + (f" (page {c.page})" if c.page else ""),
                    "source_uri": s.uri or s.title, "updated": s.fetched_at.strftime("%Y-%m-%d"),
                    "score": round(meaning[i], 3)})
    return out
