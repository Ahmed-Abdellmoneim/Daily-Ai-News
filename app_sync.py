"""Sync collected stories to the AI Radar app's database (Supabase).

Run by `python news.py --app-only` (workflow .github/workflows/app-sync.yml).
It never sends email and never touches data/seen.json, so the daily email job
works exactly as before whether or not the app is set up.

Steps, all through the app's `pipeline` Edge Function:
  1. ingest   every story the collectors found (new ones are added, known ones
              get fresh upvote/comment counts)
  2. content  article text for new stories, so the AI explains the real thing
  3. process  AI summaries, "explain like I'm new", topics, breaking-news push
  4. digest   the daily brief and the morning push for users whose hour it is

Needs SUPABASE_URL and SUPABASE_SECRET_KEY. Without them it says so and exits
cleanly. Only a wrong key or an unreachable project fails the run (so GitHub
shows a red X); every other hiccup is logged and the next run picks it up.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

try:  # article text extraction; without it the AI works from feed text only
    import trafilatura
except ImportError:  # pragma: no cover
    trafilatura = None

USER_AGENT = "Mozilla/5.0 (compatible; ai-radar-sync/1.0; +https://github.com)"  # for news sites
# Supabase refuses secret keys from anything that looks like a browser, so the
# pipeline calls must not send a "Mozilla/..." User-Agent.
API_USER_AGENT = "ai-radar-sync/1.0 (python-requests)"
HF_BASE = "https://huggingface.co"
INGEST_BATCH = 50
CONTENT_BATCH = 25
CONTENT_WORKERS = 6
MAX_CONTENT_FETCHES = 120
MAX_PAGE_BYTES = 4_000_000
MIN_ARTICLE_CHARS = 280


def log(msg: str):
    print(f"[app] {msg}", flush=True)


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, ""))
    except ValueError:
        return default


class Fatal(Exception):
    """The project can't be reached or the key is wrong: worth a red X."""


class Pipeline:
    def __init__(self, base_url: str, key: str):
        self.url = base_url.rstrip("/") + "/functions/v1/pipeline"
        self.session = requests.Session()
        self.session.headers.update({"apikey": key, "Content-Type": "application/json",
                                     "User-Agent": API_USER_AGENT})

    def call(self, action: str, timeout: int = 60, **payload) -> dict:
        body = json.dumps({"action": action, **payload}, ensure_ascii=False, default=str)
        last = None
        for attempt in range(3):
            try:
                resp = self.session.post(self.url, data=body.encode("utf-8"), timeout=timeout)
            except requests.RequestException as exc:
                last = f"network error: {type(exc).__name__}"
                time.sleep(3 * (attempt + 1))
                continue
            if resp.status_code in (401, 403):
                raise Fatal(f"{action}: the project refused the key (HTTP {resp.status_code}). "
                            "Check the SUPABASE_SECRET_KEY secret.")
            if resp.status_code == 404:
                raise Fatal(f"{action}: no pipeline function at this project (HTTP 404). "
                            "Check SUPABASE_URL and that the functions are deployed.")
            if resp.status_code in (429, 502, 503, 504) or resp.status_code >= 520:
                last = f"HTTP {resp.status_code}"
                time.sleep(5 * (attempt + 1))
                continue
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if not resp.ok:
                # The function's own error (logged in the project too): not worth retrying.
                err = data.get("error") if isinstance(data, dict) else None
                detail = err.get("message") if isinstance(err, dict) else err
                raise RuntimeError(f"{action}: HTTP {resp.status_code} {str(detail or '')[:300]}")
            return data if isinstance(data, dict) else {}
        raise RuntimeError(f"{action}: gave up after 3 tries ({last})")


# ---------------------------------------------------------------- mapping

def source_payload(src: dict) -> dict:
    return {
        "id": src["id"],
        "name": src["name"],
        "kind": src["kind"],
        "category": src["cat"],
        # Seeded sources keep the homepage set in the database unless one is given here.
        "homepage": src.get("homepage") or (src["url"] if src["kind"] == "page" else None),
    }


def item_payload(src: dict, it: dict) -> dict:
    extra = it.get("extra") or {}
    content = extra.get("content")
    payload = {
        "source_id": src["id"],
        "external_id": str(it["id"])[:500],
        "url": it["url"],
        "title": it["title"],
        "published_at": it.get("published"),
        "category": src["cat"],
        # Hacker News "summaries" are only point counts, which the signals already carry.
        "raw_summary": extra.get("raw_summary") or (it.get("summary") if src["id"] != "hacker-news" else None),
        "content": content,
        "content_source": "feed" if content else None,
        "image_url": extra.get("image_url"),
        "author": extra.get("author"),
        "discussion_url": extra.get("discussion_url"),
        "signals": extra.get("signals") or {},
    }
    return {k: v for k, v in payload.items() if v not in (None, "")}


def build_payloads(results) -> tuple[list[dict], list[dict]]:
    sources, items, seen = [], [], set()
    for src, found in results:
        if not src.get("id"):
            continue
        sources.append(source_payload(src))
        for it in found:
            key = (src["id"], str(it["id"]))
            if key in seen or not it.get("url") or not it.get("title"):
                continue
            seen.add(key)
            items.append(item_payload(src, it))
    return sources, items


# ---------------------------------------------------------------- article text

YAML_FRONT_MATTER = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.DOTALL)
MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
HTML_TAG = re.compile(r"<[^>]+>")


def fetch_model_card(model_id: str) -> dict:
    """Hugging Face models: the model card (README) says what the model is."""
    resp = requests.get(f"{HF_BASE}/{model_id}/raw/main/README.md",
                        headers={"User-Agent": USER_AGENT}, timeout=(10, 20))
    if resp.status_code != 200:
        return {}
    text = YAML_FRONT_MATTER.sub("", resp.text)
    text = HTML_TAG.sub(" ", MD_IMAGE.sub("", text))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return {"content": text[:20000], "source": "hf_model_card"} if len(text) >= 120 else {}


def fetch_article(url: str) -> dict:
    if trafilatura is None:
        return {}
    with requests.get(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.5"},
                      timeout=(10, 20), stream=True, allow_redirects=True) as resp:
        if resp.status_code != 200:
            return {}
        ctype = resp.headers.get("Content-Type", "").lower()
        if "html" not in ctype and "xml" not in ctype:
            return {}  # PDFs, videos, images: the AI works from the title and feed text
        raw, size = [], 0
        for chunk in resp.iter_content(64 * 1024):
            raw.append(chunk)
            size += len(chunk)
            if size > MAX_PAGE_BYTES:
                break
        html = b"".join(raw).decode(resp.encoding or "utf-8", errors="replace")
        final_url = resp.url
    out = trafilatura.extract(html, url=final_url, output_format="json", with_metadata=True,
                              include_comments=False, include_tables=False, favor_precision=True,
                              deduplicate=True)
    if not out:
        return {}
    doc = json.loads(out)
    text = (doc.get("text") or "").strip()
    result = {
        "source": "trafilatura",
        "published_at": doc.get("date") or None,
        "image_url": doc.get("image") if str(doc.get("image") or "").startswith("http") else None,
        "author": (doc.get("author") or "")[:200] or None,
    }
    if len(text) >= MIN_ARTICLE_CHARS:
        result["content"] = text[:20000]
    return result


def fetch_content(entry: dict) -> dict:
    row = {"id": entry["id"], "content": None}
    try:
        external = str(entry.get("externalId") or "")
        if entry.get("sourceKind") == "hf_models" and external.startswith("hfmodel:"):
            got = fetch_model_card(external.split(":", 1)[1])
        elif urlparse(entry.get("url") or "").scheme in ("http", "https"):
            got = fetch_article(entry["url"])
        else:
            got = {}
        row.update({k: v for k, v in got.items() if v})
    except Exception as exc:  # one bad page never stops the rest
        log(f"content: {urlparse(entry.get('url') or '').netloc or '?'}: {type(exc).__name__}")
    row.setdefault("source", "none")
    return row


def sync_content(pipe: Pipeline, need: list[dict], deadline: float) -> tuple[int, int]:
    need = need[:MAX_CONTENT_FETCHES]
    if not need:
        return 0, 0
    ok = none = 0
    with ThreadPoolExecutor(max_workers=CONTENT_WORKERS) as pool:
        for start in range(0, len(need), CONTENT_BATCH):
            if time.monotonic() > deadline:
                log("content: out of time, the next run continues")
                break
            rows = list(pool.map(fetch_content, need[start:start + CONTENT_BATCH]))
            try:
                res = pipe.call("content", items=rows)
                ok += int(res.get("ok") or 0)
                none += int(res.get("none") or 0)
            except RuntimeError as exc:
                log(str(exc))
    return ok, none


# ---------------------------------------------------------------- run

def settings() -> tuple[str, str] | None:
    base_url = (os.environ.get("SUPABASE_URL") or "").strip()
    key = (os.environ.get("SUPABASE_SECRET_KEY") or "").strip()
    return (base_url, key) if base_url and key else None


def run(results) -> int:
    if not settings():
        log("SUPABASE_URL / SUPABASE_SECRET_KEY not set: skipping the app sync.")
        return 0
    base_url, key = settings()

    started = time.monotonic()
    budget = env_int("APP_SYNC_MINUTES", 12) * 60
    pipe = Pipeline(base_url, key)
    try:
        sources, items = build_payloads(results)
        log(f"collected {len(items)} stories from {len(sources)} sources")

        # 1) ingest
        totals = {"inserted": 0, "updated": 0, "merged": 0}
        need: dict[str, dict] = {}
        try:
            # An empty list still returns the stories waiting for text (an earlier run may have stopped early).
            for start in range(0, max(len(items), 1), INGEST_BATCH):
                res = pipe.call("ingest", items=items[start:start + INGEST_BATCH],
                                sources=sources if start == 0 else [])
                for k in totals:
                    totals[k] += int(res.get(k) or 0)
                for entry in res.get("needContent") or []:
                    if entry.get("id"):
                        need[entry["id"]] = entry
        except RuntimeError as exc:
            raise Fatal(f"{exc}. Free projects pause after a week without use: restore it in the "
                        "Supabase dashboard if so.") from exc
        log(f"ingest: {totals['inserted']} new, {totals['updated']} refreshed, "
            f"{totals['merged']} merged into existing stories")

        # 2) article text
        ok, none = sync_content(pipe, list(need.values()), started + budget * 0.4)
        if need:
            log(f"content: {ok} articles stored, {none} without readable text")

        # 3) AI enrichment, clustering, breaking news
        max_calls = env_int("APP_SYNC_PROCESS_CALLS", 15)
        done = {"ready": 0, "hidden": 0, "failed": 0, "breaking": 0}
        calls, remaining, model = 0, None, ""
        while calls < max_calls and time.monotonic() - started < budget:
            try:
                res = pipe.call("process", timeout=170)
            except RuntimeError as exc:
                log(str(exc))
                break
            calls += 1
            for k in done:
                done[k] += int(res.get(k) or 0)
            model = res.get("model") or model
            remaining = int(res.get("remaining") or 0)
            if not res.get("claimed") or remaining == 0:
                break  # nothing left, or the rest is still waiting for article text
            time.sleep(4)  # stay well inside the free AI tier's per-minute limit
        log(f"process: {calls} batches, {done['ready']} enriched, {done['hidden']} hidden as not about AI, "
            f"{done['failed']} not enriched, {done['breaking']} breaking pushes"
            + (f", model {model}" if model else "") + (f", {remaining} still queued" if remaining else ""))

        # 4) daily brief + morning push (the function only sends once per user per day)
        try:
            res = pipe.call("digest", timeout=120)
            log(f"digest: brief {'created' if res.get('brief') else 'unchanged'}, "
                f"{res.get('fresh', 0)} fresh stories, {res.get('sent', 0)} pushes sent")
        except RuntimeError as exc:
            log(str(exc))

        try:
            st = pipe.call("status")
            log(f"status: {st.get('ready')} stories live, {st.get('pending')} pending, "
                f"AI {'on' if st.get('ai') else 'off (add GEMINI_API_KEY to the functions)'}")
        except RuntimeError as exc:
            log(str(exc))
        return 0
    except Fatal as exc:
        log(f"FAILED: {exc}")
        return 1
    except Exception as exc:
        log(f"stopped early: {type(exc).__name__}: {exc}")
        return 0


if __name__ == "__main__":
    print("Run it through news.py: python news.py --app-only", file=sys.stderr)
    sys.exit(2)
