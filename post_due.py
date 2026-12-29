#!/usr/bin/env python3
"""Runs on GitHub, not on the laptop: posts today's Short from this website to Instagram and Facebook, once each.

    python post_due.py               post today's item at 7 PM India time (only when queue.json says "live": true)
    python post_due.py --rehearse    prepare the next item on Instagram and check the Page; publishes nothing

queue.json lists what to post and when; posted.json remembers what went out. Before each public step "started" is
saved to the website first, so a run that dies half way is never repeated: a person has to look.
Needs META_TOKEN (a repository secret). Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
INDIA = dt.timezone(dt.timedelta(hours=5, minutes=30))
POST_HOUR = 19
EARLY_MINUTES = 60          # a run that starts this much early waits; an earlier one leaves
GRAPH = os.environ.get("GRAPH_HOST", "https://graph.facebook.com")
GRAPH_VIDEO = os.environ.get("GRAPH_VIDEO_HOST", "https://graph-video.facebook.com")
VERSION = "v26.0"
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "20"))
POLL_TRIES = 45


class PostError(Exception):
    """A plain reason why something was not posted. Never holds the token."""


def _clean(text: str) -> str:
    token = os.environ.get("META_TOKEN", "").strip()
    return (text.replace(token, "[token]") if token else text)[:300]


def _send(request: urllib.request.Request, timeout: int = 300) -> dict[str, Any]:
    request.add_header("Authorization", "Bearer " + os.environ["META_TOKEN"].strip())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return json.loads(reply.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        raise PostError(_clean(f"Meta refused ({error.code}): {error.read().decode('utf-8', 'replace')}")) from None
    except (OSError, ValueError) as error:
        raise PostError(_clean(f"no clear answer from Meta: {error}")) from None


def get(path: str, **fields: str) -> dict[str, Any]:
    return _send(urllib.request.Request(f"{GRAPH}/{VERSION}/{path}?{urllib.parse.urlencode(fields)}"))


def post(url: str, fields: dict[str, str], piece: tuple[str, bytes] | None = None) -> dict[str, Any]:
    if piece is None:
        return _send(urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST"))
    mark = uuid.uuid4().hex
    body = b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
    body += (f'--{mark}\r\nContent-Disposition: form-data; name="video_file_chunk"; filename="{piece[0]}"\r\n'
             "Content-Type: application/octet-stream\r\n\r\n").encode() + piece[1] + f"\r\n--{mark}--\r\n".encode()
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", f"multipart/form-data; boundary={mark}")
    return _send(request)


def fetch(item: dict, site: str) -> bytes:
    """The video from the website, checked byte for byte against the one that was approved."""
    try:
        with urllib.request.urlopen(f"{site}/{item['video']}", timeout=300) as reply:
            data = reply.read()
    except OSError as error:
        raise PostError(f"the website did not give the video: {error}") from None
    if hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise PostError("the video on the website is not the approved file")
    return data


def prepare_instagram(item: dict, queue: dict) -> str:
    """Instagram copies the video from the website; nothing is public yet."""
    made = post(f"{GRAPH}/{VERSION}/{queue['instagram_id']}/media", {
        "media_type": "REELS", "video_url": f"{queue['site']}/{item['video']}", "caption": item["caption"],
        "share_to_feed": "true", "thumb_offset": "1500", "is_ai_generated": "true"})
    for _ in range(POLL_TRIES):
        state = get(made["id"], fields="status_code,status")
        if state.get("status_code") == "FINISHED":
            return str(made["id"])
        if state.get("status_code") in {"ERROR", "EXPIRED"}:
            raise PostError(_clean(f"Instagram could not use the video: {state.get('status')}"))
        time.sleep(POLL_SECONDS)
    raise PostError("Instagram was still preparing the video after 15 minutes")


def publish_instagram(ready: str, item: dict, queue: dict) -> str:
    media = post(f"{GRAPH}/{VERSION}/{queue['instagram_id']}/media_publish", {"creation_id": ready})["id"]
    try:
        return str(get(media, fields="permalink").get("permalink") or media)
    except PostError:
        return str(media)               # it is posted; only the link is missing


def prepare_facebook(item: dict, queue: dict) -> str:
    """Send the file in pieces; nothing is public before the finish call."""
    data, url = fetch(item, queue["site"]), f"{GRAPH_VIDEO}/{VERSION}/{queue['page_id']}/videos"
    begun = post(url, {"upload_phase": "start", "file_size": str(len(data))})
    session, start, end = begun["upload_session_id"], int(begun["start_offset"]), int(begun["end_offset"])
    while start < end:
        sent = post(url, {"upload_phase": "transfer", "upload_session_id": session, "start_offset": str(start)},
                    (Path(item["video"]).name, data[start:end]))
        start, end = int(sent["start_offset"]), int(sent["end_offset"])
    return f"{session}|{begun['video_id']}"


def publish_facebook(ready: str, item: dict, queue: dict) -> str:
    session, video_id = ready.split("|")
    done = post(f"{GRAPH_VIDEO}/{VERSION}/{queue['page_id']}/videos", {
        "upload_phase": "finish", "upload_session_id": session, "title": item["title"], "description": item["caption"]})
    if not done.get("success"):
        raise PostError("Facebook did not confirm the post")
    return f"https://www.facebook.com/watch/?v={video_id}"


PLATFORMS: dict[str, tuple[Callable, Callable]] = {
    "instagram": (prepare_instagram, publish_instagram), "facebook": (prepare_facebook, publish_facebook)}


def save(posted: dict, note: str) -> None:
    """Write posted.json and put it on the website; an error here stops the run before anything goes public."""
    (HERE / "posted.json").write_text(json.dumps(posted, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if os.environ.get("NO_GIT"):
        return
    for command in (["add", "posted.json"], ["commit", "-m", note], ["pull", "--rebase"], ["push"]):
        done = subprocess.run(["git", *command], cwd=HERE, capture_output=True, text=True)
        if done.returncode:
            raise PostError(f"could not save the record (git {command[0]}): {done.stderr.strip()[-200:]}")


def post_item(item: dict, queue: dict, posted: dict) -> list[str]:
    """Post one item everywhere it is still missing. Returns the problems, one line each."""
    problems = []
    for name in item["platforms"]:
        before = posted.get(item["id"], {}).get(name, {}).get("status")
        if before == "posted":
            print(f"{name}: already posted")
            continue
        if before == "started":
            problems.append(f"{name}: an earlier run stopped half way; look at the account, nothing was sent again")
            continue
        prepare, publish = PLATFORMS[name]

        def record(posted_now: dict, **fields: str) -> dict:
            return {**posted_now, item["id"]: {**posted_now.get(item["id"], {}), name: fields}}

        try:
            ready = prepare(item, queue)
            now = dt.datetime.now(INDIA).isoformat(timespec="seconds")
            save(record(posted, status="started", at=now), f"{item['id']} {name}: started")
            posted = record(posted, status="started", at=now)
            link = publish(ready, item, queue)
            posted = record(posted, status="posted", at=now, link=link)
            save(posted, f"{item['id']} {name}: posted")
            print(f"{name}: posted {link}")
        except (PostError, KeyError) as error:
            problems.append(f"{name}: {_clean(str(error))}")
    return problems


def wait_for_evening(now: dt.datetime) -> bool:
    """True when it is time to post; waits a little when the run started early."""
    minutes = (now.replace(hour=POST_HOUR, minute=0, second=0, microsecond=0) - now).total_seconds() / 60
    if minutes > EARLY_MINUTES:
        return False
    if minutes > 0:
        time.sleep(minutes * 60)
    return True


def unfinished(item: dict, posted: dict) -> list[str]:
    return [p for p in item["platforms"] if posted.get(item["id"], {}).get(p, {}).get("status") != "posted"]


def rehearse(queue: dict, posted: dict) -> int:
    item = next((i for i in queue["items"] if unfinished(i, posted)), None)
    if not item:
        print("nothing left to rehearse")
        return 0
    fetch(item, queue["site"])
    print(f"{item['id']}: the website gives the approved file")
    print("Facebook Page:", get(queue["page_id"], fields="name").get("name"))
    prepare_instagram(item, queue)
    print("Instagram accepted the video. Nothing was published.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rehearse", action="store_true")
    args = parser.parse_args(argv)
    queue = json.loads((HERE / "queue.json").read_text(encoding="utf-8"))
    posted = json.loads((HERE / "posted.json").read_text(encoding="utf-8"))
    if not args.rehearse and not queue.get("live"):
        print("The queue is switched off; nothing posted.")
        return 0
    if not os.environ.get("META_TOKEN"):
        print("META_TOKEN is missing: add it under Settings > Secrets and variables > Actions", file=sys.stderr)
        return 1
    if args.rehearse:
        try:
            return rehearse(queue, posted)
        except (PostError, KeyError) as error:
            print(_clean(str(error)), file=sys.stderr)
            return 1
    now = dt.datetime.now(INDIA)
    today, yesterday = now.date().isoformat(), (now.date() - dt.timedelta(days=1)).isoformat()
    problems = [f"{i['id']}: missed yesterday on {', '.join(unfinished(i, posted))}; give it a new date"
                for i in queue["items"] if i["date"] == yesterday and unfinished(i, posted)]
    item = next((i for i in queue["items"] if i["date"] == today), None)
    if item is None:
        print("Nothing is due today.")
    elif not wait_for_evening(now):
        print("Too early; the evening run posts it.")
    else:
        problems += post_item(item, queue, posted)
    for line in problems:
        print(line, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
