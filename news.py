"""Daily AI news digest.

Collects new items from the sources in SOURCES, skips anything already
reported (data/seen.json), writes a full report page to docs/, and emails
a short headline digest. Everything here runs on free services.
"""

from __future__ import annotations

import html
import json
import os
import re
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
SEEN_FILE = ROOT / "data" / "seen.json"
DOCS = ROOT / "docs"

HEADLINES_PER_CATEGORY = 5
MAX_AGE_DAYS = 3          # ignore dated items older than this
SEEN_KEEP_DAYS = 90       # forget seen ids after this
USER_AGENT = "Mozilla/5.0 (compatible; daily-ai-news/1.0; +https://github.com)"

CATEGORIES = [
    ("models", "🚀 New model releases"),
    ("research", "📄 Important research papers"),
    ("general", "📰 General AI news"),
    ("tools", "🛠️ Tools and open source"),
]

AI_WORDS = re.compile(
    r"\b(AI|A\.I\.|LLMs?|GPT|Claude|Gemini|Llama|Mistral|DeepSeek|Qwen|OpenAI|Anthropic|"
    r"DeepMind|machine learning|neural|transformer|diffusion|chatbot|agents?|"
    r"artificial intelligence|model)\b",
    re.IGNORECASE,
)

# kind: rss | page | hf_papers | hf_models. "id" is stable: the AI Radar app keys sources by it.
SOURCES = [
    # New model releases
    {"id": "openai", "name": "OpenAI", "cat": "models", "kind": "rss", "url": "https://openai.com/news/rss.xml"},
    {"id": "google-deepmind", "name": "Google DeepMind", "cat": "models", "kind": "rss", "url": "https://deepmind.google/blog/rss.xml"},
    {"id": "google-ai", "name": "Google AI", "cat": "models", "kind": "rss", "url": "https://blog.google/technology/ai/rss/"},
    {"id": "anthropic", "name": "Anthropic", "cat": "models", "kind": "page", "url": "https://www.anthropic.com/news",
     "link_pattern": r"^/news/[a-z0-9-]+/?$"},
    {"id": "meta-ai", "name": "Meta AI", "cat": "models", "kind": "page", "url": "https://ai.meta.com/blog/",
     "link_pattern": r"^(https://ai\.meta\.com)?/blog/[a-z0-9-]+/?$"},
    {"id": "mistral-ai", "name": "Mistral AI", "cat": "models", "kind": "page", "url": "https://mistral.ai/news",
     "link_pattern": r"^(https://mistral\.ai)?/news/[a-z0-9-]+/?$"},
    {"id": "hf-trending", "name": "Hugging Face trending", "cat": "models", "kind": "hf_models",
     "url": "https://huggingface.co/api/models?sort=trendingScore&direction=-1&limit=40&full=false"},
    # Research
    {"id": "hf-papers", "name": "Hugging Face Daily Papers", "cat": "research", "kind": "hf_papers",
     "url": "https://huggingface.co/api/daily_papers"},
    # General
    {"id": "techcrunch", "name": "TechCrunch", "cat": "general", "kind": "rss",
     "url": "https://techcrunch.com/category/artificial-intelligence/feed/"},
    {"id": "the-verge", "name": "The Verge", "cat": "general", "kind": "rss",
     "url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"},
    {"id": "mit-tech-review", "name": "MIT Technology Review", "cat": "general", "kind": "rss",
     "url": "https://www.technologyreview.com/topic/artificial-intelligence/feed"},
    {"id": "hacker-news", "name": "Hacker News", "cat": "general", "kind": "rss", "url": "https://hnrss.org/frontpage?points=150",
     "ai_only": True},
    # Tools and open source
    {"id": "hf-blog", "name": "Hugging Face blog", "cat": "tools", "kind": "rss", "url": "https://huggingface.co/blog/feed.xml"},
    {"id": "github-blog", "name": "GitHub blog", "cat": "tools", "kind": "rss", "url": "https://github.blog/ai-and-ml/feed/"},
]


# ---------------------------------------------------------------- helpers

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def clean_text(raw: str | None, limit: int = 320) -> str:
    if not raw:
        return ""
    text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit].rsplit(" ", 1)[0] + "…"
    return text


def fetch(url: str, as_json: bool = False):
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    resp.raise_for_status()
    return resp.json() if as_json else resp.text


def parse_date(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    try:  # time.struct_time from feedparser
        return datetime(*value[:6], tzinfo=timezone.utc)
    except Exception:
        return None


def item(source, title, url, summary="", published=None, score=None, uid=None, **extra):
    """One collected story. `extra` (fuller text, image, author, signals,
    discussion link) is only used by the AI Radar app sync, never the email."""
    return {
        "id": uid or url,
        "title": clean_text(title, 200),
        "url": url,
        "summary": clean_text(summary),
        "source": source["name"],
        "cat": source["cat"],
        "published": published.isoformat() if published else None,
        "score": score,
        "extra": {k: v for k, v in extra.items() if v not in (None, "", {}, [])},
    }


HN_POINTS = re.compile(r"Points:\s*(\d+)", re.IGNORECASE)
HN_COMMENTS = re.compile(r"#\s*Comments:\s*(\d+)", re.IGNORECASE)


def entry_image(e) -> str | None:
    for key in ("media_content", "media_thumbnail"):
        for m in e.get(key) or []:
            url = m.get("url")
            if url and url.startswith("http"):
                return url
    for link in e.get("links") or []:
        if link.get("rel") == "enclosure" and str(link.get("type", "")).startswith("image/"):
            return link.get("href")
    return None


# ---------------------------------------------------------------- collectors

def collect_rss(src):
    feed = feedparser.parse(fetch(src["url"]))
    if feed.bozo and not feed.entries:
        raise RuntimeError(f"unreadable feed: {feed.bozo_exception}")
    cutoff = now_utc() - timedelta(days=MAX_AGE_DAYS)
    out = []
    for e in feed.entries:
        published = parse_date(e.get("published_parsed") or e.get("updated_parsed"))
        if published and published < cutoff:
            continue
        title = e.get("title", "")
        if src.get("ai_only") and not AI_WORDS.search(title):
            continue
        link = e.get("link")
        if not link:
            continue
        raw = e.get("summary", "")
        signals, app_summary = {}, raw
        if src.get("id") == "hacker-news":
            pts, com = HN_POINTS.search(raw or ""), HN_COMMENTS.search(raw or "")
            if pts:
                signals["hn_points"] = int(pts.group(1))
            if com:
                signals["hn_comments"] = int(com.group(1))
            app_summary = ""  # hnrss summaries are just the links and counts
        content = (e.get("content") or [{}])[0].get("value") if e.get("content") else None
        out.append(item(
            src, title, link, raw, published, uid=e.get("id") or link,
            raw_summary=clean_text(app_summary, 2000) or None,
            content=clean_text(content, 20000) if content and len(content) > 1500 else None,
            image_url=entry_image(e),
            author=e.get("author"),
            discussion_url=e.get("comments") if src.get("id") == "hacker-news" else None,
            signals=signals,
        ))
    return out


def collect_page(src):
    """For sites without RSS: every article link on the listing page."""
    soup = BeautifulSoup(fetch(src["url"]), "html.parser")
    pattern = re.compile(src["link_pattern"])
    out, seen_urls = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].split("?")[0].split("#")[0]
        if not pattern.match(href):
            continue
        url = urljoin(src["url"], href)
        if url in seen_urls or url.rstrip("/") == src["url"].rstrip("/"):
            continue
        heading = a.find(["h1", "h2", "h3", "h4"])
        title = (heading or a).get_text(" ", strip=True)
        if len(title) < 8:
            continue
        seen_urls.add(url)
        out.append(item(src, title, url, uid=url))
    return out


def collect_hf_papers(src):
    data = fetch(src["url"], as_json=True)
    cutoff = now_utc() - timedelta(days=MAX_AGE_DAYS)
    out = []
    for entry in data:
        paper = entry.get("paper", {})
        published = parse_date(entry.get("publishedAt") or paper.get("publishedAt"))
        if published and published < cutoff:
            continue
        pid = paper.get("id")
        if not pid:
            continue
        abstract = paper.get("summary", "")
        out.append(item(
            src, paper.get("title") or entry.get("title", ""),
            f"https://huggingface.co/papers/{pid}",
            abstract, published,
            score=paper.get("upvotes", 0), uid=f"hfpaper:{pid}",
            raw_summary=clean_text(abstract, 2000),
            content=clean_text(abstract, 20000),
            image_url=entry.get("thumbnail") or paper.get("thumbnail"),
            signals={"upvotes": paper.get("upvotes", 0) or 0, "comments": entry.get("numComments", 0) or 0},
        ))
    out.sort(key=lambda x: x["score"] or 0, reverse=True)
    return out


def collect_hf_models(src):
    data = fetch(src["url"], as_json=True)
    cutoff = now_utc() - timedelta(days=30)  # new models only, not old favourites
    out = []
    for m in data:
        created = parse_date(m.get("createdAt"))
        if not created or created < cutoff:
            continue
        mid = m.get("id") or m.get("modelId")
        tag = m.get("pipeline_tag") or "model"
        out.append(item(
            src, mid, f"https://huggingface.co/{mid}",
            f"Trending {tag} on Hugging Face · {m.get('likes', 0)} likes", created,
            score=m.get("trendingScore"), uid=f"hfmodel:{mid}",
            signals={k: v for k, v in (("likes", m.get("likes")), ("downloads", m.get("downloads")),
                                       ("trending_score", m.get("trendingScore"))) if isinstance(v, (int, float))},
        ))
    return out


COLLECTORS = {"rss": collect_rss, "page": collect_page,
              "hf_papers": collect_hf_papers, "hf_models": collect_hf_models}


# ---------------------------------------------------------------- state

def load_seen() -> dict:
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text())
    return {"items": {}, "sources": []}


def save_seen(seen: dict):
    cutoff = (now_utc() - timedelta(days=SEEN_KEEP_DAYS)).isoformat()
    seen["items"] = {k: v for k, v in seen["items"].items() if v >= cutoff}
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(seen, indent=1, sort_keys=True))


# ---------------------------------------------------------------- rendering

def pages_base_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "owner/daily-ai-news")
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def esc(s) -> str:
    return html.escape(s or "", quote=True)


PAGE_CSS = """
body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:760px;margin:0 auto;
padding:24px 16px;color:#1f2328;background:#fff;line-height:1.5}
h1{font-size:26px;margin:0 0 4px}h2{font-size:20px;margin:32px 0 8px;border-bottom:1px solid #d0d7de;padding-bottom:6px}
.meta{color:#656d76;font-size:13px}.item{margin:14px 0}.item a.t{font-weight:600;color:#0969da;text-decoration:none}
.item p{margin:4px 0 0;color:#424a53;font-size:14px}nav a{margin-right:12px}footer{margin-top:40px;color:#656d76;font-size:12px}
@media (prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}.item p{color:#c9d1d9}
h2{border-color:#30363d}.item a.t{color:#58a6ff}}
"""


def render_page(date_str: str, grouped: dict, failures: list[str]) -> str:
    parts = [f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>",
             "<meta name='viewport' content='width=device-width,initial-scale=1'>",
             f"<title>AI news · {date_str}</title><style>{PAGE_CSS}</style></head><body>",
             f"<h1>AI news · {date_str}</h1>",
             "<p class='meta'><a href='index.html'>All reports</a></p><nav>"]
    for key, label in CATEGORIES:
        if grouped.get(key):
            parts.append(f"<a href='#{key}'>{esc(label)} ({len(grouped[key])})</a>")
    parts.append("</nav>")
    for key, label in CATEGORIES:
        items = grouped.get(key)
        if not items:
            continue
        parts.append(f"<h2 id='{key}'>{esc(label)}</h2>")
        for it in items:
            score = f" · {it['score']} upvotes" if it["cat"] == "research" and it["score"] else ""
            parts.append(
                f"<div class='item'><a class='t' href='{esc(it['url'])}'>{esc(it['title'])}</a>"
                f"<div class='meta'>{esc(it['source'])}{score}</div>"
                + (f"<p>{esc(it['summary'])}</p>" if it["summary"] else "") + "</div>")
    if failures:
        parts.append(f"<footer>Couldn't reach today: {esc(', '.join(failures))}</footer>")
    parts.append("</body></html>")
    return "".join(parts)


def render_index() -> str:
    reports = sorted((p.stem for p in DOCS.glob("20??-??-??.html")), reverse=True)
    links = "".join(f"<div class='item'><a class='t' href='{d}.html'>{d}</a></div>" for d in reports)
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Daily AI news</title><style>{PAGE_CSS}</style></head><body>"
            f"<h1>Daily AI news</h1><p class='meta'>Every report, newest first.</p>{links}</body></html>")


def render_email(date_str: str, grouped: dict, page_url: str) -> str:
    s = ("font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
         "max-width:640px;margin:0 auto;color:#1f2328;line-height:1.45")
    out = [f"<div style='{s}'>",
           f"<h1 style='font-size:22px;margin:0 0 4px'>AI news · {date_str}</h1>",
           f"<p style='color:#656d76;font-size:13px;margin:0 0 16px'>"
           f"<a href='{page_url}' style='color:#0969da'>Open the full report with summaries →</a></p>"]
    for key, label in CATEGORIES:
        items = grouped.get(key)
        if not items:
            continue
        out.append(f"<h2 style='font-size:17px;margin:22px 0 6px;border-bottom:1px solid #d0d7de;"
                   f"padding-bottom:4px'>{esc(label)}</h2><ul style='padding-left:18px;margin:0'>")
        for it in items[:HEADLINES_PER_CATEGORY]:
            out.append(f"<li style='margin:6px 0'><a href='{esc(it['url'])}' style='color:#0969da;"
                       f"text-decoration:none'>{esc(it['title'])}</a> "
                       f"<span style='color:#656d76;font-size:12px'>· {esc(it['source'])}</span></li>")
        out.append("</ul>")
        more = len(items) - HEADLINES_PER_CATEGORY
        label_more = f"See {more} more and summaries" if more > 0 else "See summaries"
        out.append(f"<p style='margin:6px 0 0;font-size:13px'><a href='{page_url}#{key}' "
                   f"style='color:#0969da'>{label_more} →</a></p>")
    out.append("</div>")
    return "".join(out)


def send_email(subject: str, html_body: str):
    sender = os.environ["GMAIL_ADDRESS"]
    password = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "")
    to = os.environ.get("REPORT_TO") or sender
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, f"Daily AI News <{sender}>", to
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as smtp:
        smtp.login(sender, password)
        smtp.sendmail(sender, [a.strip() for a in to.split(",")], msg.as_string())


# ---------------------------------------------------------------- main

def collect_all() -> tuple[list[tuple[dict, list]], list[str]]:
    """Runs every collector. One broken source never stops the others."""
    results, failures = [], []
    for src in SOURCES:
        try:
            results.append((src, COLLECTORS[src["kind"]](src)))
        except Exception as exc:
            print(f"[warn] {src['name']}: {exc}", file=sys.stderr)
            failures.append(src["name"])
    return results, failures


def main() -> int:
    if "--app-only" in sys.argv:
        # AI Radar app refresh: collect and sync. No email, seen list untouched.
        import app_sync
        if not app_sync.settings():
            return app_sync.run([])  # explains what's missing, collects nothing
        results, _ = collect_all()
        return app_sync.run(results)

    dry_run = os.environ.get("DRY_RUN") == "1"
    cairo = timezone(timedelta(hours=2))
    date_str = datetime.now(cairo).strftime("%Y-%m-%d")
    if os.environ.get("SKIP_IF_SENT_TODAY") == "1" and (DOCS / f"{date_str}.html").exists():
        print(f"Catch-up run: today's report ({date_str}) already went out.")
        return 0
    seen = load_seen()
    stamp = now_utc().isoformat()

    new_items = []
    results, failures = collect_all()
    for src, found in results:
        first_time = src["name"] not in seen["sources"]
        fresh = [it for it in found if it["id"] not in seen["items"]]
        for it in found:
            seen["items"][it["id"]] = stamp
        if first_time:
            seen["sources"].append(src["name"])
            # Undated listings would dump their whole archive on the first run.
            if src["kind"] in ("page", "hf_models"):
                print(f"[info] {src['name']}: first run, remembered {len(found)} existing items")
                continue
        print(f"[info] {src['name']}: {len(found)} found, {len(fresh)} new")
        new_items.extend(fresh)

    grouped: dict[str, list] = {}
    for it in new_items:
        grouped.setdefault(it["cat"], []).append(it)
    for key, items in grouped.items():
        if key == "research":
            items.sort(key=lambda x: x["score"] or 0, reverse=True)
        else:
            items.sort(key=lambda x: x["published"] or "", reverse=True)

    if not new_items:
        print("Nothing new today: no email sent.")
        save_seen(seen)
        return 0

    DOCS.mkdir(exist_ok=True)
    (DOCS / f"{date_str}.html").write_text(render_page(date_str, grouped, failures))
    (DOCS / "index.html").write_text(render_index())
    (DOCS / ".nojekyll").touch()
    page_url = f"{pages_base_url()}{date_str}.html"

    counts = ", ".join(f"{len(grouped[k])} {k}" for k, _ in CATEGORIES if grouped.get(k))
    subject = f"AI news {date_str}: {counts}"
    body = render_email(date_str, grouped, page_url)
    if dry_run:
        (ROOT / "email_preview.html").write_text(body)
        print(f"DRY_RUN: wrote email_preview.html ({subject})")
    else:
        send_email(subject, body)
        print(f"Sent: {subject}")
    save_seen(seen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
