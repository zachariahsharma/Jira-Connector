"""AutoLaser's door into Jira: the laser-cutter queue, and moving tickets forward.

AutoLaser (the laser-cutter kiosk) never holds Jira credentials. It reaches
this file over SSH with one restricted key whose forced command is laser-ssh,
which pipes this file into the running jira-connector container:

    python - queue   KNOWN_IDS="1,2"   -> JSON list of Machinery = "Laser Cutter"
                                          tickets, with each DXF (and the first
                                          picture) it doesn't already have
    python - move    MOVES=<base64>    -> JSON list, one result per move

AutoLaser moves a ticket Ready to Fabricate -> Manufacturing when its plate
starts cutting, and Manufacturing -> Post Processing once every copy is cut.
Those are the only moves allowed, only on laser-cutter tickets, and only while
the ticket is still in the move's source status, so Jira never goes backwards.
The CNC Router side (JiraConnector.py) never sees laser-cutter tickets.
"""

import base64
import json
import os
import re
import sys
from urllib.parse import urlsplit

import requests

LASER_JQL = 'Machinery = "Laser Cutter"'
QUEUE_FIELDS = "summary,status,attachment,updated,priority,duedate,parent,customfield_10202,customfield_10206,customfield_10207"
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp")
MAX_IMAGE_BYTES = 1_000_000  # keeps the first sync's SSH payload small
MAX_DXF_BYTES = 25_000_000

ALLOWED_MOVES = {("Ready to Fabricate", "Manufacturing"), ("Manufacturing", "Post Processing")}
KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")
MAX_MOVES = 40


def jira_session():
    """(base URL, requests session) from the connector's own .env."""
    session = requests.Session()
    session.auth = os.environ["JIRA_USERNAME"], os.environ["JIRA_PASSWORD"]
    return os.environ["JIRA_SERVER"].rstrip("/"), session


# --- the queue -------------------------------------------------------------------


def value(field):
    return field.get("value") if isinstance(field, dict) else field


def epic(parent):
    """The ticket's subsystem: its parent epic, if it has one."""
    if not parent:
        return None
    return dict(key=parent["key"], name=parent.get("fields", {}).get("summary") or parent["key"])


class Queue:
    def __init__(self, base, session, known_ids):
        self.base, self.session, self.known = base, session, set(known_ids)

    def fetch(self, url, **params):
        if urlsplit(url)[:2] != urlsplit(self.base)[:2]:
            raise ValueError("Unexpected attachment origin")
        response = self.session.get(url, params=params, timeout=25, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"Jira HTTP {response.status_code}")
        return response

    def download(self, attachment):
        raw = self.fetch(attachment["content"]).content
        if len(raw) != attachment["size"]:
            raise RuntimeError("Incomplete attachment")
        return base64.b64encode(raw).decode()

    def first_image(self, attachments):
        """The ticket's first picture, for its home-screen card. None if it has none."""
        for a in attachments:
            if not a["filename"].lower().endswith(IMAGE_TYPES) or a["size"] > MAX_IMAGE_BYTES:
                continue
            item = dict(id=str(a["id"]), name=a["filename"])
            if item["id"] not in self.known:
                try:
                    item["data"] = self.download(a)
                except (RuntimeError, ValueError, requests.RequestException):
                    continue  # a picture is optional: never let it block the queue
            return item
        return None

    def dxfs(self, attachments):
        files = []
        for a in attachments:
            if not a["filename"].lower().endswith(".dxf"):
                continue
            item = dict(id=str(a["id"]), name=a["filename"])
            if a["size"] > MAX_DXF_BYTES:
                item["error"] = "DXF exceeds 25 MB"
            elif item["id"] not in self.known:
                item["data"] = self.download(a)
            files.append(item)
        return files

    def ticket(self, issue):
        f = issue["fields"]
        return dict(
            key=issue["key"],
            title=f["summary"],
            status=f["status"]["name"],
            material=value(f["customfield_10202"]),
            thickness=value(f["customfield_10207"]),
            qty=f["customfield_10206"],
            updated=f["updated"],
            files=self.dxfs(f["attachment"]),
            image=self.first_image(f["attachment"]),
            priority=(f.get("priority") or {}).get("name"),
            due=f.get("duedate"),
            epic=epic(f.get("parent")),
        )

    def tickets(self):
        """Every laser-cutter ticket, paged; raises rather than return a partial queue."""
        result, seen = [], set()
        while True:
            page = self.fetch(self.base + "/rest/api/2/search", jql=LASER_JQL + " ORDER BY key ASC",
                              fields=QUEUE_FIELDS, startAt=len(result), maxResults=100).json()
            if page["startAt"] != len(result) or (not page["issues"] and len(result) < page["total"]):
                raise RuntimeError("Incomplete Jira page")
            for issue in page["issues"]:
                if issue["key"] in seen:
                    raise RuntimeError("Queue changed during pagination")
                seen.add(issue["key"])
                result.append(self.ticket(issue))
            if len(result) == page["total"]:
                return result
            if len(result) > page["total"]:
                raise RuntimeError("Queue changed during pagination")


# --- moving tickets forward ------------------------------------------------------------


def decode_moves(encoded):
    """AutoLaser's base64 JSON [{key, source, target}], capped at MAX_MOVES."""
    moves = json.loads(base64.b64decode(encoded, validate=True))
    if not isinstance(moves, list):
        raise ValueError("MOVES must be a list")
    return [m if isinstance(m, dict) else {} for m in moves[:MAX_MOVES]]


def valid_keys(moves):
    return sorted({str(m.get("key", "")) for m in moves if KEY.fullmatch(str(m.get("key", "")))})


def why_not(move, current):
    """Why this move can't be made against `current` {key: status}; None if it can."""
    key, source, target = str(move.get("key", "")), move.get("source"), move.get("target")
    if not KEY.fullmatch(key):
        return "skipped: not a ticket key"
    if (source, target) not in ALLOWED_MOVES:
        return "skipped: not an allowed move"
    if key not in current:
        return "skipped: not a laser-cutter ticket"
    if current[key] != source:
        return f"skipped: ticket is in {current[key]}"
    return None


def apply_moves(moves, current, transition):
    """One result per move, in order. transition(key, target) -> "moved" or "error: ...".

    `current` is updated as moves land, so Ready -> Manufacturing -> Post Processing
    for one ticket can go through in a single call.
    """
    current = dict(current)
    results = []
    for move in moves:
        reason = why_not(move, current)
        if reason is None:
            try:
                reason = transition(move["key"], move["target"])
            except requests.RequestException as exc:
                reason = f"error: {exc.__class__.__name__}"
            if reason == "moved":
                current[move["key"]] = move["target"]
        results.append(reason)
    return results


class Mover:
    def __init__(self, base, session):
        self.base, self.session = base, session

    def statuses(self, keys):
        """{key: status} for the keys that really are laser-cutter tickets."""
        if not keys:
            return {}
        jql = f'{LASER_JQL} AND key in ({",".join(keys)})'
        # warn: a deleted ticket must not make Jira reject the whole query.
        page = self.session.get(self.base + "/rest/api/2/search", timeout=25,
                                params=dict(jql=jql, fields="status", maxResults=100, validateQuery="warn"))
        page.raise_for_status()
        return {issue["key"]: issue["fields"]["status"]["name"] for issue in page.json()["issues"]}

    def transition(self, key, target):
        url = f"{self.base}/rest/api/2/issue/{key}/transitions"
        options = self.session.get(url, timeout=25)
        if options.status_code != 200:
            return f"error: Jira HTTP {options.status_code}"
        match = [t for t in options.json()["transitions"] if t["to"]["name"] == target]
        if not match:
            return f"error: no transition to {target}"
        done = self.session.post(url, json={"transition": {"id": match[0]["id"]}}, timeout=25)
        return "moved" if done.status_code == 204 else f"error: Jira HTTP {done.status_code}"

    def run(self, moves):
        return apply_moves(moves, self.statuses(valid_keys(moves)), self.transition)


def main(argv):
    command = argv[1] if len(argv) > 1 else ""
    base, session = jira_session()
    if command == "queue":
        known = os.environ.get("KNOWN_IDS", "").split(",")
        print(json.dumps(Queue(base, session, known).tickets()))
    elif command == "move":
        print(json.dumps(Mover(base, session).run(decode_moves(os.environ.get("MOVES", "")))))
    else:
        sys.exit("usage: laser.py queue|move")


if __name__ == "__main__":
    main(sys.argv)
