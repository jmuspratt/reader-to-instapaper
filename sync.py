#!/usr/bin/env python3
"""Send Readwise Reader documents to Instapaper.

Reader is the single inbox. Every document in the Reader Library
(Inbox, Later, Shortlist) that Instapaper can show on a Kobo is sent
to Instapaper once. Sent IDs and the last check time are stored in
`synced.json`. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
STATE_FILE = ROOT / "synced.json"

READER_LIST_URL = "https://readwise.io/api/v3/list/"
INSTAPAPER_ADD_URL = "https://www.instapaper.com/api/add"

LIBRARY_LOCATIONS = ("new", "later", "shortlist")
ALL_LOCATIONS = (*LIBRARY_LOCATIONS, "archive", "feed")

# Kobo shows Instapaper web articles only.
CATEGORIES = {"article", "rss"}

# Overlap between runs, so a document saved during a run is not missed.
CHECK_OVERLAP = timedelta(minutes=10)
# Safety net: check the whole library once a day, in case a move in Reader
# did not change `updated_at`.
FULL_CHECK_EVERY = timedelta(hours=24)


class FatalError(Exception):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def load_env(path: Path) -> None:
    """Read KEY=VALUE lines into os.environ. Real env vars win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def require_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise FatalError(f"Missing {name}. Set it in .env or the environment.")
    return value


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"last_checked": None, "synced": {}}
    return json.loads(STATE_FILE.read_text())


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE_FILE)


def http(req: urllib.request.Request) -> tuple[int, dict, bytes]:
    """Send a request. Return status, headers, body. Never raise on HTTP status."""
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def fetch_reader_documents(
    token: str, location: str, tag: str | None, updated_after: str | None
) -> list[dict]:
    params = {"location": location}
    if tag:
        params["tag"] = tag
    if updated_after:
        params["updatedAfter"] = updated_after

    docs: list[dict] = []
    while True:
        url = f"{READER_LIST_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Token {token}"})
        status, headers, body = http(req)

        if status == 429:
            wait = int(headers.get("Retry-After", "60"))
            print(f"Readwise Reader rate limit. Waiting {wait}s.")
            time.sleep(wait)
            continue
        if status in (401, 403):
            raise FatalError("Readwise Reader rejected the token. Check READWISE_TOKEN.")
        if status != 200:
            raise FatalError(f"Readwise Reader list failed: HTTP {status}: {body[:200]!r}")

        data = json.loads(body)
        docs.extend(data.get("results", []))
        cursor = data.get("nextPageCursor")
        if not cursor:
            return docs
        params["pageCursor"] = cursor


def is_sendable(doc: dict) -> bool:
    if doc.get("parent_id"):
        return False
    if doc.get("category") not in CATEGORIES:
        return False
    source = doc.get("source_url") or ""
    return source.startswith(("http://", "https://"))


def bookmark_id_from_response(body: bytes) -> int | None:
    """Find the bookmark ID in an Instapaper add response, if there is one."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict):
        if isinstance(data.get("bookmark"), dict):
            data = data["bookmark"]
        elif isinstance(data.get("bookmarks"), list):
            data = data["bookmarks"]
    if isinstance(data, list):
        # API 1.1 style: a list of objects, one with type "bookmark".
        data = next((d for d in data if isinstance(d, dict)
                     and d.get("type", "bookmark") == "bookmark"), None)
    if not isinstance(data, dict):
        return None
    for key in ("id", "bookmark_id"):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def response_shape(body: bytes) -> str:
    """Describe a response by its top-level keys only, never its content."""
    try:
        data = json.loads(body)
    except ValueError:
        return "not JSON"
    if isinstance(data, dict):
        return "keys " + ", ".join(sorted(data)) if data else "empty object"
    return type(data).__name__


def send_to_instapaper(username: str, password: str, url: str, title: str) -> tuple[int, int | None]:
    """Return the status (201 on success) and the bookmark ID, if Instapaper sent one."""
    token = os.environ.get("INSTAPAPER_ACCESS_TOKEN", "")
    if token:
        req = urllib.request.Request(
            "https://www.instapaper.com/api/2/bookmarks",
            data=json.dumps({"url": url, "title": title}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        status, _, body = http(req)
        if status != 200:
            return status, None
        bookmark_id = bookmark_id_from_response(body)
        if bookmark_id is None:
            print(f"  note: no bookmark ID in Instapaper's response ({response_shape(body)}); "
                  "linking by URL instead.")
        return 201, bookmark_id
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    form = {"url": url}
    if title:
        form["title"] = title
    req = urllib.request.Request(
        INSTAPAPER_ADD_URL,
        data=urllib.parse.urlencode(form).encode(),
        headers={"Authorization": f"Basic {auth}"},
        method="POST",
    )
    status, _, _ = http(req)
    return status, None


def find_bookmark(item: dict, by_id: dict, by_url: dict) -> dict | None:
    """Find a synced item's bookmark: by stored ID if known, else by URL.

    A stored ID wins, because Instapaper may save a different URL than the
    one sent, and a URL may be deleted and saved again under a new ID.
    """
    if item.get("instapaper_id") is not None:
        return by_id.get(item["instapaper_id"])
    return by_url.get(item.get("url"))


def sync_archives(token: str, state: dict, dry_run: bool = False) -> int:
    """Apply explicit Instapaper archives to previously sent Reader documents."""
    ip_token = os.environ.get("INSTAPAPER_ACCESS_TOKEN")
    if not ip_token:
        print("Archive sync skipped: INSTAPAPER_ACCESS_TOKEN is not set.")
        return 0
    archived_by_id, archived_by_url = {}, {}
    offset = 0
    while True:
        query = urllib.parse.urlencode({"section": "archive", "limit": 500, "offset": offset})
        req = urllib.request.Request(
            f"https://www.instapaper.com/api/2/bookmarks?{query}",
            headers={"Authorization": f"Bearer {ip_token}"},
        )
        status, _, body = http(req)
        if status != 200:
            raise FatalError(f"Instapaper archive list failed: HTTP {status}")
        bookmarks = json.loads(body)["bookmarks"]
        for b in bookmarks:
            if b.get("archived"):
                archived_by_id[b["id"]] = b
                if b.get("url"):
                    archived_by_url[b["url"]] = b
        if len(bookmarks) < 500:
            break
        offset += len(bookmarks)

    failed = archived = 0
    for doc_id, item in state["synced"].items():
        if item.get("deleted_in_reader_at") or item.get("marked_only") or item.get("archived_in_reader_at"):
            continue
        if not find_bookmark(item, archived_by_id, archived_by_url):
            continue
        if dry_run:
            print(f"  would archive in Reader: {item.get('title') or item['url']}")
            continue
        req = urllib.request.Request(
            f"https://readwise.io/api/v3/update/{urllib.parse.quote(doc_id, safe='')}/",
            data=json.dumps({"location": "archive"}).encode(),
            headers={"Authorization": f"Token {token}", "Content-Type": "application/json"},
            method="PATCH",
        )
        status, _, _ = http(req)
        if status == 200:
            item["archived_in_reader_at"] = now_utc().isoformat(timespec="seconds")
            save_state(state)
            archived += 1
            print(f"  archived in Reader: {item.get('title') or item['url']}")
        elif status in (401, 403):
            raise FatalError("Readwise rejected archive update authentication.")
        elif status == 404:
            # The Reader document was deleted outside this sync. Record it as
            # gone so every sync path skips it, instead of failing every run.
            item["deleted_in_reader_at"] = now_utc().isoformat(timespec="seconds")
            save_state(state)
            print(f"  gone from Reader, skipping from now on: {item.get('title') or item['url']}")
        else:
            failed += 1
            print(f"  archive failed (HTTP {status}), retry next run: {item.get('title') or item['url']}")
        time.sleep(1.3)  # Reader update limit: 50/minute.
    print(f"Archive sync: {archived} archived in Reader, {failed} failed.")
    return failed


def sync_reader_archives(token: str, state: dict, dry_run: bool = False) -> int:
    """Mirror Reader archives to known, previously sent Instapaper bookmarks."""
    ip_token = os.environ.get("INSTAPAPER_ACCESS_TOKEN")
    if not ip_token:
        return 0
    reader_ids = {d["id"] for d in fetch_reader_documents(token, "archive", None, None)}
    candidates = {key: item for key, item in state["synced"].items()
                  if key in reader_ids and not item.get("deleted_in_reader_at") and not item.get("marked_only")
                  and not item.get("archived_in_instapaper_at")}
    if not candidates:
        return 0
    by_id, by_url = {}, {}
    offset = 0
    while True:
        query = urllib.parse.urlencode({"since": 1, "limit": 500, "offset": offset})
        req = urllib.request.Request(
            f"https://www.instapaper.com/api/2/bookmarks?{query}",
            headers={"Authorization": f"Bearer {ip_token}"},
        )
        status, _, body = http(req)
        if status != 200:
            raise FatalError(f"Instapaper bookmark list failed: HTTP {status}")
        page = json.loads(body)
        for bookmark in page["bookmarks"]:
            by_id[bookmark["id"]] = bookmark
            if bookmark.get("url"):
                by_url[bookmark["url"]] = bookmark
        count = len(page["bookmarks"]) + len(page.get("deleted_ids", []))
        if count < 500:
            break
        offset += count
    failed = archived = 0
    for doc_id, item in candidates.items():
        bookmark = find_bookmark(item, by_id, by_url)
        if not bookmark:
            continue  # Deleted/missing bookmarks are never recreated.
        if dry_run:
            if not bookmark["archived"]:
                print(f"  would archive in Instapaper: {item.get('title') or item['url']}")
            continue
        if not bookmark["archived"]:
            req = urllib.request.Request(
                f"https://www.instapaper.com/api/2/bookmarks/{bookmark['id']}/move",
                data=json.dumps({"section": "archive"}).encode(),
                headers={"Authorization": f"Bearer {ip_token}", "Content-Type": "application/json"},
                method="POST",
            )
            status, _, _ = http(req)
            if status != 200:
                if status in (401, 403):
                    raise FatalError("Instapaper rejected archive update authentication.")
                failed += 1
                print(f"  Instapaper archive failed (HTTP {status}), retry next run.")
                continue
            archived += 1
            print(f"  archived in Instapaper: {item.get('title') or item['url']}")
        item["archived_in_instapaper_at"] = now_utc().isoformat(timespec="seconds")
        # Prevent our own archive from being treated as a new reverse event.
        item.setdefault("archived_in_reader_at", now_utc().isoformat(timespec="seconds"))
        save_state(state)
    print(f"Reader archive sync: {archived} archived in Instapaper, {failed} failed.")
    return failed


def sync_likes_and_deletions(token: str, state: dict, dry_run: bool = False) -> int:
    """Use explicit deleted IDs; missing URLs alone never authorize deletion."""
    ip_token = os.environ.get("INSTAPAPER_ACCESS_TOKEN")
    if not ip_token:
        return 0
    by_id, by_url, deleted_ids = {}, {}, set()
    offset = 0
    while True:
        query = urllib.parse.urlencode({"since": 1, "limit": 500, "offset": offset})
        status, _, body = http(urllib.request.Request(
            f"https://www.instapaper.com/api/2/bookmarks?{query}",
            headers={"Authorization": f"Bearer {ip_token}"},
        ))
        if status != 200:
            raise FatalError(f"Instapaper changes list failed: HTTP {status}")
        page = json.loads(body)
        for bookmark in page["bookmarks"]:
            by_id[bookmark["id"]] = bookmark
            if bookmark.get("url"):
                by_url[bookmark["url"]] = bookmark
        deleted_ids.update(page.get("deleted_ids", []))
        count = len(page["bookmarks"]) + len(page.get("deleted_ids", []))
        if count < 500:
            break
        offset += count
    failed = liked = deleted = 0
    for doc_id, item in state["synced"].items():
        if item.get("marked_only") or item.get("deleted_in_reader_at"):
            continue
        # Prefer the stored identity: a URL may have been deleted and saved again.
        bookmark = find_bookmark(item, by_id, by_url)
        bookmark_id = item.get("instapaper_id")
        if bookmark_id is None and bookmark:
            bookmark_id = bookmark["id"]
            if not dry_run:
                item["instapaper_id"] = bookmark_id
        deleting = bookmark_id is not None and bookmark_id in deleted_ids
        liking = (bookmark and bookmark.get("liked") and not item.get("liked_in_reader_at"))
        if not deleting and not liking:
            continue
        action = "delete" if deleting else "tag liked"
        if dry_run:
            print(f"  would {action} in Reader: {item.get('title') or item['url']}")
            continue
        encoded_id = urllib.parse.quote(doc_id, safe="")
        headers = {"Authorization": f"Token {token}"}
        if deleting:
            req = urllib.request.Request(
                f"https://readwise.io/api/v3/delete/{encoded_id}/",
                headers=headers, method="DELETE",
            )
        else:
            # Reader's tags update replaces the list, so read current tags first.
            status, _, body = http(urllib.request.Request(
                f"https://readwise.io/api/v3/list/?id={encoded_id}", headers=headers,
            ))
            if status != 200:
                failed += 1
                continue
            docs = json.loads(body)["results"]
            if not docs:
                continue
            tags = docs[0].get("tags") or {}
            names = [v.get("name", k) for k, v in tags.items()] if isinstance(tags, dict) else list(tags)
            if "liked" not in names:
                names.append("liked")
            req = urllib.request.Request(
                f"https://readwise.io/api/v3/update/{encoded_id}/",
                data=json.dumps({"tags": names}).encode(),
                headers={**headers, "Content-Type": "application/json"}, method="PATCH",
            )
        status, _, _ = http(req)
        if status in ((204, 404) if deleting else (200,)):
            item["deleted_in_reader_at" if deleting else "liked_in_reader_at"] = now_utc().isoformat(timespec="seconds")
            save_state(state)
            deleted += int(deleting)
            liked += int(not deleting)
            print(f"  {action} in Reader: {item.get('title') or item['url']}")
        elif status in (401, 403):
            raise FatalError("Readwise rejected like/delete authentication.")
        else:
            failed += 1
            print(f"  {action} failed (HTTP {status}), retry next run.")
        time.sleep(3.1)  # Reader deletes: 20/minute.
    if not dry_run:
        save_state(state)
    print(f"Likes/deletions: {liked} tagged, {deleted} deleted in Reader, {failed} failed.")
    return failed


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Send Readwise Reader documents to Instapaper.")
    p.add_argument(
        "--location",
        action="append",
        choices=ALL_LOCATIONS,
        help="Readwise Reader location to check. Repeat for more. Default: new, later, shortlist.",
    )
    p.add_argument("--tag", help="Only send documents with this Readwise Reader tag.")
    p.add_argument("--full", action="store_true", help="Check all documents, not only ones updated since the last run.")
    p.add_argument("--dry-run", action="store_true", help="Print what to send. Send nothing. Change no state.")
    p.add_argument("--limit", type=int, default=0, help="Send at most N documents.")
    p.add_argument(
        "--mark-existing",
        action="store_true",
        help="Record all matching documents as sent without sending. Use once to skip a backlog.",
    )
    return p.parse_args()


def main() -> int:
    load_env(ENV_FILE)
    args = parse_args()
    locations = args.location or list(LIBRARY_LOCATIONS)

    token = require_env("READWISE_TOKEN")
    state = load_state()
    synced: dict = state["synced"]

    run_started = now_utc()
    last_full = state.get("last_full_check")
    full = (
        args.full
        or not state.get("last_checked")
        or not last_full
        or run_started - datetime.fromisoformat(last_full) > FULL_CHECK_EVERY
    )
    updated_after = None
    if not full:
        last = datetime.fromisoformat(state["last_checked"]) - CHECK_OVERLAP
        updated_after = last.isoformat(timespec="seconds")

    docs: list[dict] = []
    for location in locations:
        docs.extend(fetch_reader_documents(token, location, args.tag, updated_after))

    pending = [d for d in docs if is_sendable(d) and d["id"] not in synced]
    since = f"updated since {updated_after}" if updated_after else "all"
    print(f"Readwise Reader ({', '.join(locations)}; {since}): {len(docs)} found, {len(pending)} to send.")
    if args.limit:
        pending = pending[: args.limit]

    def record(doc: dict, **extra) -> None:
        synced[doc["id"]] = {
            "url": doc["source_url"],
            "title": doc.get("title"),
            "synced_at": now_utc().isoformat(timespec="seconds"),
            **extra,
        }

    archive_failed = 0
    if not args.mark_existing:
        archive_failed += sync_likes_and_deletions(token, state, args.dry_run)
        archive_failed += sync_archives(token, state, args.dry_run)

    if not args.mark_existing:
        archive_failed += sync_reader_archives(token, state, args.dry_run)

    if args.dry_run:
        for doc in pending:
            print(f"  would send: [{doc['category']}] {doc.get('title') or doc['source_url']}")
        return 0

    if args.mark_existing:
        for doc in pending:
            record(doc, marked_only=True)
        state["last_checked"] = run_started.isoformat(timespec="seconds")
        if full:
            state["last_full_check"] = state["last_checked"]
        save_state(state)
        print(f"Marked {len(pending)} documents as sent.")
        return 0

    username = require_env("INSTAPAPER_USERNAME") if pending and not os.environ.get("INSTAPAPER_ACCESS_TOKEN") else ""
    password = os.environ.get("INSTAPAPER_PASSWORD", "")

    sent = 0
    failed = archive_failed
    for doc in pending:
        url, title = doc["source_url"], doc.get("title") or ""
        status, bookmark_id = send_to_instapaper(username, password, url, title)
        if status == 201:
            sent += 1
            record(doc, **({"instapaper_id": bookmark_id} if bookmark_id is not None else {}))
            save_state(state)
            print(f"  sent: {title or url}")
        elif status in (401, 403):
            raise FatalError("Instapaper rejected the credentials. Check INSTAPAPER_ACCESS_TOKEN or INSTAPAPER_USERNAME/PASSWORD.")
        else:
            # 400 = bad request or rate limit. 500 = Instapaper error. Retry next run.
            failed += 1
            print(f"  failed (HTTP {status}), retry next run: {title or url}")
        time.sleep(1)

    # Move the check window forward only if nothing failed and nothing was cut by --limit.
    # Otherwise the next run looks at the same window again.
    if not failed and not args.limit:
        state["last_checked"] = run_started.isoformat(timespec="seconds")
        if full:
            state["last_full_check"] = state["last_checked"]
    save_state(state)

    print(f"Done: {sent} sent, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FatalError as err:
        print(f"error: {err}", file=sys.stderr)
        sys.exit(2)
