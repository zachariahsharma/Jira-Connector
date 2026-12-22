### Imports

from jira import JIRA
import os
from dotenv import load_dotenv
import time
import requests
import json
from attachments import DXF_NAME, STEP_NAME, VIEW_NAME, choose_part, choose_picture, current_attachments, looks_like_tube
from done import closest_user, done_tickets


load_dotenv()


### Environemnt Variables
JIRA_USERNAME = os.getenv("JIRA_USERNAME")
JIRA_PASSWORD = os.getenv("JIRA_PASSWORD")
JIRA_SERVER = os.getenv("JIRA_SERVER")
AUTOCAM_APIKEY = os.getenv("AUTOCAM_APIKEY")
BASE_URL = os.getenv("AUTOCAM_BASEURL")
# Where to read cut-and-deleted sheets; an older AutoCAM at BASE_URL may not have them.
DONE_URL = os.getenv("AUTOCAM_DONE_URL") or BASE_URL
# The Jira status a ticket moves to once AutoCAM has made all of it.
DONE_STATUS = os.getenv("JIRA_DONE_STATUS", "Manufacturing")
# Log what would move instead of changing Jira.
DRY_RUN = os.getenv("JIRA_DONE_DRY_RUN", "").lower() not in ("", "0", "false", "no")


### JIRA Setup
jira = JIRA(
    server=JIRA_SERVER,
    basic_auth=(JIRA_USERNAME, JIRA_PASSWORD),
)

### AutoCAM Setup
session = requests.Session()
session.headers.update({"Authorization": f"Bearer {AUTOCAM_APIKEY}"})
teamid = None
EMPTY_JIRA_PASS_THRESHOLD = 2
consecutive_empty_jira_passes = 0

### Helper Functions


def safe_positive_int(value):
    try:
        if value is None or value == "":
            return None
        number = int(value)
        return number if number > 0 else None
    except (ValueError, TypeError):
        return None


def safe_positive_float(value):
    try:
        if value is None or value == "":
            return None
        number = float(value)
        return number if number > 0 else None
    except (ValueError, TypeError):
        return None


def safe_json_response(response, context=""):
    """Return parsed JSON or None if the response is not usable."""
    if response is None:
        return None
    try:
        response.raise_for_status()
    except requests.exceptions.RequestException as exc:
        status = getattr(response, "status_code", "unknown")
        message = f"{context} failed with status {status}: {exc}" if context else str(exc)
        print(message)
        body = getattr(response, "text", "")
        if body:
            print(f"Response body (truncated): {body[:500]}")
        return None
    try:
        return response.json()
    except ValueError:
        snippet = response.text[:500] if hasattr(response, "text") else ""
        print(f"{context} returned non-JSON response: {snippet}")
        return None


def getTeamID():
    print("Base URL: ", BASE_URL)
    # AutoCAM moved the team lookup to tRPC; keep the old route for older servers.
    try:
        response = session.get(f"{BASE_URL}/api/trpc/teams.get")
        if response.status_code == 404:
            response = session.get(f"{BASE_URL}/api/teams")
    except requests.exceptions.RequestException as exc:
        raise Exception("Could not reach AutoCAM API for team ID") from exc
    data = safe_json_response(response, "Fetch AutoCAM team ID")
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        data = data["result"].get("data")
    if not data:
        raise Exception("AutoCAM API returned no data for team ID")
    target = data[0] if isinstance(data, list) and data else data
    teamid = target.get("id") if isinstance(target, dict) else None
    if not teamid:
        raise Exception("Could not fetch team ID from AutoCAM API")
    return teamid


def getJiraIssues():
    issues = jira.search_issues(
        'project = Hardware AND assignee = Empty AND status = "Ready to Fabricate"  and Machinery = "CNC Router"'
    )
    return issues


def handlePostgresPartCategories(Material, Thickness):
    part_category = {"material": Material, "thickness": Thickness}
    response = session.get(f"{BASE_URL}/api/pc", params=part_category)
    pc = safe_json_response(response, "Fetch part categories") or []
    for category in pc:
        if not isinstance(category, dict):
            continue
        if (
            category.get("material") == Material
            and category.get("thickness") == Thickness
        ):
            return category.get("id")
    response = session.post(f"{BASE_URL}/api/pc", json=part_category)
    created = safe_json_response(response, "Create part category")
    if created and isinstance(created, dict):
        return created.get("id")
    return None


def handlePostgresParts(Name, Epic, Ticket, Quantity, category_id, attachment):
    parts_response = session.get(f"{BASE_URL}/api/pc/{category_id}/parts")
    parts = safe_json_response(
        parts_response, f"Fetch parts for category {category_id}"
    )
    if not isinstance(parts, list):
        # Can't tell what's there: creating now could duplicate the part.
        print(f"Skipping {Ticket}: couldn't read category {category_id}'s parts.")
        return False
    existing = [part for part in parts if part.get("ticket") == Ticket]
    if existing:
        # One part per ticket: a renamed ticket renames its part instead of making another.
        if not any(part.get("name") == Name for part in existing):
            part = max(existing, key=lambda p: p.get("id") or 0)
            renamed = session.patch(f"{BASE_URL}/api/parts/{part['id']}", json={"name": Name})
            if renamed.ok:
                print(f"{Ticket}: renamed part {part['id']} from {part.get('name')!r} to {Name!r}")
            else:
                print(f"{Ticket}: couldn't rename part {part['id']}: {renamed.status_code} {renamed.text[:200]}")
        return False
    response = session.post(
        f"{BASE_URL}/api/pc/{category_id}/parts",
        files={
            "data": (
                None,
                json.dumps(
                    {
                        "name": Name,
                        "epic": Epic,
                        "ticket": Ticket,
                        "quantity": Quantity,
                    }
                ),
                "application/json",
            ),
            "file": (attachment.filename, attachment.get(), "application/octet-stream"),
        },
    )
    created = safe_json_response(response, f"Create part for ticket {Ticket}")
    if created is not None:
        return True
    print(
        "Data sent:",
        {
            "name": Name,
            "epic": Epic,
            "ticket": Ticket,
            "quantity": Quantity,
        },
    )
    return False


def cleanUpOldParts(issue_keys: set[str], tube_tickets: set[str] = frozenset()):
    """Delete parts whose ticket left the queue, and plate parts of tickets that are box tubes."""
    if not issue_keys:
        print("No JIRA issues returned; skipping cleanup to avoid deleting everything.")
        return
    deleted_parts = []
    response = session.get(f"{BASE_URL}/api/pc")
    categories = safe_json_response(response, "Fetch part categories for cleanup")
    if categories is None:
        return
    if not isinstance(categories, list):
        categories = []
    for pc in categories:
        category_id = pc.get("id") if isinstance(pc, dict) else None
        if not category_id:
            continue
        parts_response = session.get(f"{BASE_URL}/api/pc/{category_id}/parts")
        parts = safe_json_response(
            parts_response, f"Fetch parts for category {category_id}"
        )
        if parts is None:
            continue
        if not isinstance(parts, list):
            parts = []
        for part in parts:
            ticket = part.get("ticket")
            if ticket not in issue_keys or ticket in tube_tickets:
                if ticket in tube_tickets and ticket in issue_keys:
                    print(f"{ticket}: is a box tube; removing its plate part {part.get('id')}")
                deleted_parts.append(part)
                session.delete(f"{BASE_URL}/api/parts/{part['id']}")
        if len(parts) == 0:
            session.delete(f"{BASE_URL}/api/pc/{category_id}")


def cleanUpOldBoxTubes(issue_keys: set[str]):
    if not issue_keys:
        print(
            "No JIRA issues returned; skipping box tube cleanup to avoid deleting everything."
        )
        return
    response = session.get(f"{BASE_URL}/api/boxTubes")
    box_tubes = safe_json_response(response, "Fetch box tubes for cleanup")
    if box_tubes is None:
        return
    if not isinstance(box_tubes, list):
        box_tubes = []
    for tube in box_tubes:
        if tube.get("ticket") not in issue_keys:
            tube_id = tube.get("id")
            if not tube_id:
                continue
            delete_response = session.delete(f"{BASE_URL}/api/boxTubes/{tube_id}")
            if not delete_response.ok:
                print(
                    f"Failed to delete box tube {tube_id}: {delete_response.status_code}, {delete_response.text}"
                )


def deleteAllPartsAndCategories():
    print(
        "No JIRA issues for two consecutive passes; deleting all AutoCAM parts, categories, and box tubes."
    )
    try:
        box_tube_response = session.get(f"{BASE_URL}/api/boxTubes")
    except requests.exceptions.RequestException as exc:
        print(f"Failed to fetch box tubes for deletion: {exc}")
    else:
        box_tubes = safe_json_response(
            box_tube_response, "Fetch box tubes for deletion"
        )
        if box_tubes is None:
            return
        if not isinstance(box_tubes, list):
            box_tubes = []
        for tube in box_tubes:
            tube_id = tube.get("id")
            if not tube_id:
                continue
            delete_response = session.delete(f"{BASE_URL}/api/boxTubes/{tube_id}")
            if not delete_response.ok:
                print(
                    f"Failed to delete box tube {tube_id}: {delete_response.status_code}, {delete_response.text}"
                )
    try:
        response = session.get(f"{BASE_URL}/api/pc")
    except requests.exceptions.RequestException as exc:
        print(f"Failed to fetch part categories for deletion: {exc}")
        return
    categories = safe_json_response(response, "Fetch part categories for deletion")
    if categories is None:
        return
    if not isinstance(categories, list):
        categories = []
    for category in categories:
        category_id = category.get("id")
        if not category_id:
            continue
        try:
            parts_response = session.get(f"{BASE_URL}/api/pc/{category_id}/parts")
        except requests.exceptions.RequestException as exc:
            print(f"Failed to fetch parts for category {category_id}: {exc}")
            continue
        parts = safe_json_response(
            parts_response, f"Fetch parts for category {category_id} during deletion"
        )
        if parts is None:
            continue
        if not isinstance(parts, list):
            parts = []
        for part in parts:
            part_id = part.get("id")
            if not part_id:
                continue
            delete_response = session.delete(f"{BASE_URL}/api/parts/{part_id}")
            if not delete_response.ok:
                print(
                    f"Failed to delete part {part_id}: {delete_response.status_code}, {delete_response.text}"
                )
        delete_response = session.delete(f"{BASE_URL}/api/pc/{category_id}")
        if not delete_response.ok:
            print(
                f"Failed to delete category {category_id}: {delete_response.status_code}, {delete_response.text}"
            )


def cleanUpOldDrafts(issue_keys: set[str], drafts, issue_prefixes: set[str]):
    if not issue_keys or not drafts or not issue_prefixes:
        return
    for draft in drafts:
        ticket = draft.get("ticket")
        if not ticket or ticket in issue_keys:
            continue
        prefix = ticket.split("-")[0] if "-" in ticket else None
        if prefix and prefix in issue_prefixes:
            deleteDraft(draft["id"])


# Box tube pictures. AutoCAM sites from before pictures have no image route:
# found out once, then pictures are left alone until the connector restarts.
pictures_supported = True
# Tube id -> the Jira attachment id last sent as its picture, this run.
sent_pictures = {}


def tubeHasPicture(tube_id):
    """True or False; None when AutoCAM can't say (pictures then go unsent)."""
    global pictures_supported
    try:
        response = session.get(f"{BASE_URL}/api/boxTubes/{tube_id}/image", stream=True, timeout=30)
    except requests.RequestException as exc:
        print(f"Couldn't check box tube {tube_id}'s picture: {exc}")
        return None
    try:
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            if "json" in response.headers.get("Content-Type", ""):
                return False
            # A page, not AutoCAM's answer: this AutoCAM has no pictures yet.
            pictures_supported = False
            print("AutoCAM at AUTOCAM_BASEURL doesn't take box tube pictures yet; skipping them.")
        return None
    finally:
        response.close()


def sendTubePicture(tube_id, Ticket, picture):
    """Upload the ticket's picture as the tube's; True when AutoCAM kept it."""
    global pictures_supported
    try:
        content = picture.get()
    except Exception as exc:
        print(f"{Ticket}: couldn't download picture {picture.filename}: {exc}")
        return False
    response = session.put(
        f"{BASE_URL}/api/boxTubes/{tube_id}/image",
        files={"image": (picture.filename, content, getattr(picture, "mimeType", None) or "application/octet-stream")},
        timeout=60,
    )
    if response.ok:
        sent_pictures[tube_id] = getattr(picture, "id", picture.filename)
        print(f"{Ticket}: box tube {tube_id} picture set from {picture.filename}")
        return True
    if response.status_code in (404, 405) and "json" not in response.headers.get("Content-Type", ""):
        pictures_supported = False
        print("AutoCAM at AUTOCAM_BASEURL doesn't take box tube pictures yet; skipping them.")
    else:
        print(f"{Ticket}: AutoCAM refused picture {picture.filename}: {response.status_code} {response.text[:200]}")
    return False


def syncTubePicture(tube_id, Ticket, picture):
    """Give the tube the ticket's picture when it has none, or when the ticket's picture changed this run."""
    if not picture or not tube_id or not pictures_supported:
        return
    attachment_id = getattr(picture, "id", picture.filename)
    if sent_pictures.get(tube_id) == attachment_id:
        return
    if tube_id not in sent_pictures:
        has = tubeHasPicture(tube_id)
        if has is None:
            return
        if has:
            # Kept from before this run (or set by hand): leave it.
            sent_pictures[tube_id] = attachment_id
            return
    sendTubePicture(tube_id, Ticket, picture)


def handleBoxTubes(Name, Epic, Ticket, Quantity, teamid=teamid, attachment=None, picture=None):
    boxtubes_response = session.get(f"{BASE_URL}/api/boxTubes")
    boxtubes = safe_json_response(boxtubes_response, "Fetch box tubes")
    if not isinstance(boxtubes, list):
        # Can't tell what's there: creating now could duplicate the box tube.
        print(f"Skipping {Ticket}: couldn't read AutoCAM's box tubes.")
        return
    for boxtube in boxtubes:
        if boxtube.get("ticket") == Ticket:
            if boxtube.get("name") != Name and boxtube.get("id"):
                renamed = session.patch(f"{BASE_URL}/api/boxTubes/{boxtube['id']}", json={"name": Name})
                if renamed.ok:
                    print(f"{Ticket}: renamed box tube {boxtube['id']} to {Name!r}")
            syncTubePicture(boxtube.get("id"), Ticket, picture)
            return
    response = session.post(
        f"{BASE_URL}/api/boxTubes",
        files={
            "data": (
                None,
                json.dumps(
                    {
                        "name": Name,
                        "epic": Epic,
                        "ticket": Ticket,
                        "quantity": Quantity,
                        "teamid": teamid,
                    }
                ),
                "application/json",
            ),
            "file": (attachment.filename, attachment.get(), "application/octet-stream"),
        },
    )
    if not response.ok:
        print(
            f"Failed to create box/tube. Status: {response.status_code}, Response: {response.text}"
        )
        return response
    created = safe_json_response(response, "Create box tube")
    if isinstance(created, dict) and created.get("id"):
        sent_pictures.pop(created["id"], None)
        if picture and pictures_supported:
            sendTubePicture(created["id"], Ticket, picture)
    return response


def fetchTeamDrafts(team_id):
    """(drafts, by ticket and type, by ticket), or None when AutoCAM's drafts can't be read.

    None must stop the pass: treating a failed read as "no drafts" made a new
    copy of every incomplete ticket's draft each time AutoCAM timed out.
    """
    if not team_id:
        return None
    try:
        response = session.get(f"{BASE_URL}/api/drafts")
    except requests.exceptions.RequestException as exc:
        print(f"Failed to fetch drafts: {exc}")
        return None
    drafts = safe_json_response(response, "Fetch drafts")
    if drafts is None:
        return None
    if not isinstance(drafts, list):
        print("Fetch drafts returned unexpected payload; skipping this pass.")
        return None
    drafts = dropDuplicateDrafts(drafts)
    drafts_by_ticket_type = {}
    drafts_by_ticket = {}
    for draft in drafts:
        ticket = draft.get("ticket")
        draft_type = draft.get("type")
        if ticket and draft_type:
            drafts_by_ticket_type[(ticket, draft_type)] = draft
            drafts_by_ticket.setdefault(ticket, []).append(draft)
    return drafts, drafts_by_ticket_type, drafts_by_ticket


def dropDuplicateDrafts(drafts):
    """Keep one draft per ticket and type, deleting the others.

    The one kept has a file if any does, then is the newest.
    """
    groups = {}
    kept = []
    for draft in drafts:
        ticket = draft.get("ticket")
        if not ticket or not draft.get("type"):
            kept.append(draft)
            continue
        groups.setdefault((ticket, draft.get("type")), []).append(draft)
    for (ticket, _), group in groups.items():
        group.sort(
            key=lambda d: (bool(d.get("has_file")), str(d.get("created_at") or ""), d.get("id") or 0),
            reverse=True,
        )
        kept.append(group[0])
        for extra in group[1:]:
            if deleteDraft(extra["id"]):
                print(f"Deleted duplicate draft {extra['id']} for {ticket}; kept {group[0].get('id')}")
    return kept


def findDraftForTicket(ticket, draft_type, drafts_by_ticket_type, drafts_by_ticket):
    if not ticket:
        return None
    draft = drafts_by_ticket_type.get((ticket, draft_type))
    if draft:
        return draft
    possible = drafts_by_ticket.get(ticket, [])
    if possible:
        return possible[0]
    return None


def createDraft(team_id, draft_type, data, attachment=None):
    if not team_id:
        return None
    payload = {k: v for k, v in data.items() if v is not None}
    payload["type"] = draft_type
    files = {
        "data": (None, json.dumps(payload), "application/json"),
    }
    if attachment:
        files["file"] = (
            attachment.filename,
            attachment.get(),
            "application/octet-stream",
        )
    response = session.post(f"{BASE_URL}/api/drafts", files=files)
    draft = safe_json_response(response, f"Create draft for {data.get('ticket')}")
    if not draft or not isinstance(draft, dict):
        return None
    draft_id = draft.get("id")
    if not draft_id:
        print(f"Draft created for {data.get('ticket')} but ID missing in response.")
        return None
    return draft_id


def updateDraftMetadata(draft_id, data):
    if not data:
        return True
    response = session.patch(f"{BASE_URL}/api/drafts/{draft_id}", json=data)
    if not response.ok:
        print(
            f"Failed to update draft {draft_id}: {response.status_code}, {response.text}"
        )
        return False
    return True


def updateDraftFile(draft_id, attachment):
    if not attachment:
        return True
    files = {
        "file": (
            attachment.filename,
            attachment.get(),
            "application/octet-stream",
        )
    }
    response = session.patch(f"{BASE_URL}/api/drafts/{draft_id}/file", files=files)
    if not response.ok:
        print(
            f"Failed to upload file for draft {draft_id}: {response.status_code}, {response.text}"
        )
        return False
    return True


def deleteDraft(draft_id):
    response = session.delete(f"{BASE_URL}/api/drafts/{draft_id}")
    if not response.ok:
        print(
            f"Failed to delete draft {draft_id}: {response.status_code}, {response.text}"
        )
        return False
    return True


def finalizeDraft(draft_id):
    response = session.post(f"{BASE_URL}/api/drafts/{draft_id}/finalize")
    if not response.ok:
        print(
            f"Failed to finalize draft {draft_id}: {response.status_code}, {response.text}"
        )
        return False
    return True


def fetchDeletedPlates():
    """Every cut sheet deleted in AutoCAM, oldest first; None if they can't be read."""
    rows, after = [], 0
    while True:
        try:
            response = session.get(f"{DONE_URL}/api/deleted-plates", params={"after": after} if after else None)
        except requests.exceptions.RequestException as exc:
            print(f"Couldn't reach {DONE_URL} for deleted sheets: {exc}")
            return None
        if response.status_code == 404:
            print(f"{DONE_URL} has no /api/deleted-plates; set AUTOCAM_DONE_URL to a newer AutoCAM.")
            return None
        page = safe_json_response(response, "Fetch deleted sheets")
        if not isinstance(page, list):
            return None
        rows += page
        if len(page) < 200:
            return rows
        after = page[-1].get("id") or after


def liveTickets():
    """Tickets that still have a part or box tube in AutoCAM; None if any read fails."""
    try:
        categories = safe_json_response(session.get(f"{BASE_URL}/api/pc"), "Fetch part categories")
        if not isinstance(categories, list):
            return None
        tickets = set()
        for category in categories:
            category_id = category.get("id") if isinstance(category, dict) else None
            if not category_id:
                continue
            parts = safe_json_response(session.get(f"{BASE_URL}/api/pc/{category_id}/parts"), f"Fetch parts for category {category_id}")
            if not isinstance(parts, list):
                return None
            tickets |= {part.get("ticket") for part in parts if isinstance(part, dict)}
        tubes = safe_json_response(session.get(f"{BASE_URL}/api/boxTubes"), "Fetch box tubes")
        if not isinstance(tubes, list):
            return None
        tickets |= {tube.get("ticket") for tube in tubes if isinstance(tube, dict)}
        return tickets
    except requests.exceptions.RequestException as exc:
        print(f"Couldn't read AutoCAM's parts: {exc}")
        return None


def finishedTickets(issues):
    """{ticket: who deleted its last sheet} for this pass's tickets that AutoCAM has made in full."""
    deletions = fetchDeletedPlates()
    if not deletions:
        return {}
    live = liveTickets()
    if live is None:
        return {}
    quantities = {issue.key: safe_positive_int(issue.get_field("customfield_10206")) for issue in issues}
    done = done_tickets(deletions, live, quantities)
    return {ticket: who for ticket, who in done.items() if ticket in quantities}


def assignableUser(issue, name):
    """The Jira user who can take `issue` whose name is closest to `name`, or None."""
    if not name:
        return None
    seen, users = set(), []
    for word in [name] + name.split():
        try:
            found = jira.search_assignable_users_for_issues(username=word, issueKey=issue.key, maxResults=50)
        except Exception as exc:
            print(f"Couldn't search Jira users for {word!r}: {exc}")
            continue
        for user in found:
            key = getattr(user, "name", None) or getattr(user, "accountId", None)
            if key and key not in seen:
                seen.add(key)
                users.append(user)
    return closest_user(name, users)


def moveFinishedTicket(issue, deleted_by):
    """Move a ticket AutoCAM finished to DONE_STATUS, assigned to whoever cut it."""
    try:
        transitions = jira.transitions(issue)
    except Exception as exc:
        print(f"{issue.key}: couldn't read its transitions: {exc}")
        return
    wanted = DONE_STATUS.lower()
    transition = next(
        (t for t in transitions if (t.get("to") or {}).get("name", "").lower() == wanted or t.get("name", "").lower() == wanted),
        None,
    )
    if not transition:
        names = ", ".join(sorted({(t.get("to") or {}).get("name", t.get("name", "?")) for t in transitions}))
        print(f"{issue.key}: no way to move it to {DONE_STATUS} from here (can go to: {names})")
        return
    user = assignableUser(issue, deleted_by)
    who = getattr(user, "displayName", None) or "nobody"
    if deleted_by and not user:
        print(f"{issue.key}: no Jira user's name is close to {deleted_by!r}; leaving it unassigned")
    if DRY_RUN:
        print(f"[dry run] would move {issue.key} to {DONE_STATUS} and assign {who} (deleted by {deleted_by!r})")
        return
    try:
        jira.transition_issue(issue, transition["id"])
    except Exception as exc:
        print(f"{issue.key}: couldn't move it to {DONE_STATUS}: {exc}")
        return
    print(f"{issue.key}: AutoCAM made all of it; moved to {DONE_STATUS}")
    if user:
        try:
            jira.assign_issue(issue, getattr(user, "name", None) or user.accountId)
            print(f"{issue.key}: assigned to {who}")
        except Exception as exc:
            print(f"{issue.key}: couldn't assign {who}: {exc}")


# (ticket, its view DXFs' attachment ids, thickness) -> whether those views show a tube.
# The views are only downloaded again when the ticket's files change.
_tube_shapes = {}


def ticketType(issue, Name):
    """ "box_tube" or "part". A title naming a tube decides it; otherwise the
    ticket's view DXFs do: a plate is sheet-thin edge-on, a tube never is."""
    if Name and "tube" in Name.lower():
        return "box_tube"
    attachments, _ = current_attachments(Name, issue.get_field("attachment") or [])
    views = sorted((a for a in attachments if VIEW_NAME.match(a.filename or "")), key=lambda a: a.filename)
    if len(views) < 2:
        return "part"
    thickness = safe_positive_float(str(issue.get_field("customfield_10207")))
    key = (issue.key, tuple(str(getattr(a, "id", a.filename)) for a in views), thickness)
    if key not in _tube_shapes:
        try:
            files = {a.filename: a.get() for a in views}
        except Exception as exc:
            print(f"Could not read view DXFs on {issue.key}: {exc}")
            return "part"
        _tube_shapes[key] = looks_like_tube(files, thickness)
        if _tube_shapes[key]:
            print(f"{issue.key}: its drawings show a tube; treating it as a box tube")
    return "box_tube" if _tube_shapes[key] else "part"


def ticketPartFile(issue, draft_type):
    """(file to upload, other DXFs passed over): STEP for box tubes; STEP or DXF for parts."""
    attachments, note = current_attachments(issue.get_field("summary"), issue.get_field("attachment") or [])
    if note:
        print(f"{issue.key}: {note}")
    steps = sorted((a for a in attachments if STEP_NAME.search(a.filename)), key=lambda a: a.filename)
    if steps:
        # The jira Attachment downloads lazily, only when a part is uploaded.
        return steps[0], []
    if draft_type == "box_tube":
        return None, []
    try:
        dxfs = {a.filename: a.get() for a in attachments if DXF_NAME.search(a.filename)}
        part, skipped = choose_part(dxfs)
    except Exception as exc:
        print(f"Could not read DXF attachments on {issue.key}: {exc}")
        return None, []
    if part and skipped:
        print(f"{issue.key}: using {part.filename}; passed over {', '.join(skipped)}")
    return part, skipped


def noteSkippedDxfs(issue, used, skipped):
    """Tell the ticket which DXF became the part, once, when it had several."""
    if not skipped:
        return
    text = (
        f"AutoCAM made this part from *{used}*, the largest DXF on the ticket. "
        f"It did not use: {', '.join(skipped)}. "
        "If that's the wrong file, remove the extra DXFs or attach a STEP."
    )
    try:
        jira.add_comment(issue, text)
    except Exception as exc:
        print(f"Could not comment on {issue.key}: {exc}")


### Main Function
def processJiraIssues():
    global consecutive_empty_jira_passes
    issues = getJiraIssues()
    issue_count = len(issues)
    issue_keys = {issue.key for issue in issues}
    issue_prefixes = {key.split("-")[0] for key in issue_keys if "-" in key}
    fetched = fetchTeamDrafts(teamid)
    if fetched is None:
        print("Skipping this pass: couldn't read AutoCAM's drafts, so new ones could be duplicates.")
        return
    drafts, drafts_by_ticket_type, drafts_by_ticket = fetched

    if issue_count == 0:
        consecutive_empty_jira_passes += 1
        print(
            f"No JIRA issues found. Empty pass count: {consecutive_empty_jira_passes}"
        )
    else:
        consecutive_empty_jira_passes = 0

    print("issues found:", issue_count)

    # Tickets AutoCAM has made in full go on to the next column; never make their parts again.
    try:
        finished = finishedTickets(issues)
    except Exception as exc:
        print(f"Couldn't work out finished tickets: {exc}")
        finished = {}
    for issue in issues:
        if issue.key in finished:
            moveFinishedTicket(issue, finished[issue.key])

    processed = 0
    tube_tickets = set()
    for issue in issues:
        Ticket = issue.key
        if Ticket in finished:
            continue
        Name = issue.get_field("summary")
        if isinstance(Name, str):
            Name = Name.strip()
        draft_type = ticketType(issue, Name)
        if draft_type == "box_tube":
            tube_tickets.add(Ticket)
        attachment, skipped_dxfs = ticketPartFile(issue, draft_type)

        Epic = None
        epic_link = issue.get_field("customfield_10110")
        if epic_link:
            try:
                epic_summary = jira.issue(epic_link).get_field("summary")
                Epic = str(epic_summary).strip() if epic_summary else None
            except Exception as e:
                print(f"Unable to fetch epic for {Ticket}: {e}")

        Quantity = safe_positive_int(issue.get_field("customfield_10206"))
        Material = issue.get_field("customfield_10202")
        if Material:
            Material = str(Material).strip()
            if Material == "":
                Material = None
        Thickness = safe_positive_float(str(issue.get_field("customfield_10207")))
        existing_draft = findDraftForTicket(
            Ticket, draft_type, drafts_by_ticket_type, drafts_by_ticket
        )
        if existing_draft and existing_draft.get("type") != draft_type:
            print(
                f"Draft {existing_draft.get('id')} type mismatch for {Ticket}; recreating."
            )
            if deleteDraft(existing_draft.get("id")):
                existing_draft = None

        draft_metadata = {
            "name": Name,
            "epic": Epic,
            "ticket": Ticket,
            "quantity": Quantity,
        }
        if draft_type == "part":
            draft_metadata["pending_category"] = (
                {"material": Material, "thickness": Thickness}
                if Material and Thickness
                else None
            )

        has_attachment = attachment is not None
        common_complete = (
            bool(Name)
            and bool(Epic)
            and bool(Ticket)
            and Quantity is not None
            and has_attachment
        )
        if draft_type == "part":
            is_complete = common_complete and bool(Material) and Thickness is not None
        else:
            is_complete = common_complete
        print(
            f"Processing {Ticket}: complete={is_complete} Material={Material} Thickness={Thickness}"
        )
        if not is_complete:
            if existing_draft:
                updateDraftMetadata(existing_draft["id"], draft_metadata)
                if attachment:
                    needs_file = (
                        not existing_draft.get("has_file")
                        or existing_draft.get("file_name") != attachment.filename
                    )
                    if needs_file and updateDraftFile(existing_draft["id"], attachment):
                        existing_draft["has_file"] = True
                        existing_draft["file_name"] = attachment.filename
            else:
                createDraft(teamid, draft_type, draft_metadata, attachment)
            continue

        if existing_draft:
            metadata_updated = updateDraftMetadata(existing_draft["id"], draft_metadata)
            if not metadata_updated:
                continue
            needs_file = attachment and (
                not existing_draft.get("has_file")
                or existing_draft.get("file_name") != attachment.filename
            )
            if needs_file and not updateDraftFile(existing_draft["id"], attachment):
                continue
            if finalizeDraft(existing_draft["id"]):
                processed += 1
                drafts_by_ticket_type.pop((Ticket, draft_type), None)
            continue

        if draft_type == "box_tube":
            picture = choose_picture(Name, issue.get_field("attachment") or [])
            handleBoxTubes(Name, Epic, Ticket, Quantity, teamid, attachment, picture)
            processed += 1
            continue

        category_id = handlePostgresPartCategories(Material, Thickness)
        if category_id:
            if handlePostgresParts(Name, Epic, Ticket, Quantity, category_id, attachment):
                noteSkippedDxfs(issue, attachment.filename, skipped_dxfs)
            processed += 1

    print(f"Finished processing issues. {processed} processed.")
    cleanUpOldParts(issue_keys, tube_tickets)
    cleanUpOldBoxTubes(issue_keys)
    cleanUpOldDrafts(issue_keys, drafts, issue_prefixes)
    if issue_count == 0 and consecutive_empty_jira_passes >= EMPTY_JIRA_PASS_THRESHOLD:
        deleteAllPartsAndCategories()
        consecutive_empty_jira_passes = 0


if __name__ == "__main__":
    teamid = getTeamID()
    while True:
        processJiraIssues()
        time.sleep(60)
