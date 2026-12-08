"""Choose which Jira attachments become AutoCAM part files.

AutoCAM takes one file per part: a STEP solid, or a 2D DXF outline that the
Fusion runner extrudes to the category thickness. Jira tickets carry what
people and the BOM uploader attach:

- "<PN>.step" / "<PN>.stp"           3D model (preferred when present)
- "<PN>.dxf"                          profile (BOM uploader puts it on layer PROFILE)
- "<PN>_POCKET_<depth>.dxf"           pockets <depth> inches deep, merged into the profile
- "<PN>_FRONT.dxf", "_TOP", ...       view exports; the largest view is the plate face.
                                      If several views show holes or curves the part is
                                      not flat (a block or tube) and needs a STEP instead.
- several unrelated DXFs              several parts on one ticket (e.g. flat patterns)
"""

import re
from dataclasses import dataclass

STEP_NAME = re.compile(r"\.(step|stp)$", re.I)
DXF_NAME = re.compile(r"\.dxf$", re.I)
POCKET_NAME = re.compile(r"^(?P<base>.+?)_POCKET_(?P<depth>\d*\.?\d+)\.dxf$", re.I)
VIEW_NAME = re.compile(r"^(?P<base>.+?)_(?P<view>FRONT|BACK|TOP|BOTTOM|LEFT|RIGHT)\.dxf$", re.I)
COORD_CODES = {"10", "20", "11", "21"}


@dataclass(frozen=True)
class PartFile:
    """One AutoCAM part to create from a ticket."""

    label: str  # distinguishes parts when a ticket has several; "" otherwise
    filename: str
    content: bytes

    def get(self):
        """Same call as a jira Attachment, so upload helpers take either."""
        return self.content


def split_entities(text):
    """Return (before, entity_pairs, after) around the ENTITIES section body."""
    lines = text.replace("\r\n", "\n").split("\n")
    for i in range(0, len(lines) - 3, 2):
        if lines[i].strip() == "0" and lines[i + 1].strip() == "SECTION" and lines[i + 3].strip() == "ENTITIES":
            start = i + 4
            for j in range(start, len(lines) - 1, 2):
                if lines[j].strip() == "0" and lines[j + 1].strip() == "ENDSEC":
                    return lines[:start], lines[start:j], lines[j:]
    raise ValueError("DXF has no ENTITIES section")


def outline_area(content):
    """Bounding-box area of a DXF's entities, in drawing units; 0 if unreadable."""
    try:
        _, body, _ = split_entities(content.decode("latin-1"))
    except ValueError:
        return 0.0
    xs, ys = [], []
    for i in range(0, len(body) - 1, 2):
        code, value = body[i].strip(), body[i + 1].strip()
        if code in COORD_CODES:
            try:
                (xs if code in ("10", "11") else ys).append(float(value))
            except ValueError:
                continue
    if not xs or not ys:
        return 0.0
    return (max(xs) - min(xs)) * (max(ys) - min(ys))


def has_features(content):
    """True if a DXF draws anything besides straight lines (holes, arcs, curves)."""
    try:
        _, body, _ = split_entities(content.decode("latin-1"))
    except ValueError:
        return False
    kinds = {body[i + 1].strip().upper() for i in range(0, len(body) - 1, 2) if body[i].strip() == "0"}
    return bool(kinds - {"LINE"})


def relayer(body, layer):
    out = list(body)
    for i in range(0, len(out) - 1, 2):
        if out[i].strip() == "8":
            out[i + 1] = layer
    return out


def merge_pockets(profile, pockets):
    """Append each pocket DXF's entities to the profile on layer POCKET_<depth>."""
    if not pockets:
        return profile
    before, body, after = split_entities(profile.decode("latin-1"))
    merged = list(body)
    for depth, content in sorted(pockets.items(), key=lambda item: float(item[0])):
        _, pocket_body, _ = split_entities(content.decode("latin-1"))
        merged += relayer(pocket_body, f"POCKET_{depth}")
    return "\n".join(before + merged + after).encode("latin-1")


def choose_part_files(files):
    """Map {filename: bytes} from a ticket to the PartFiles AutoCAM should get."""
    steps = sorted(name for name in files if STEP_NAME.search(name))
    if steps:
        return [PartFile("", steps[0], files[steps[0]])]
    groups = {}
    for name in sorted(n for n in files if DXF_NAME.search(n)):
        pocket, view = POCKET_NAME.match(name), VIEW_NAME.match(name)
        if pocket:
            groups.setdefault(pocket.group("base"), {}).setdefault("pockets", {})[pocket.group("depth")] = files[name]
        elif view:
            groups.setdefault(view.group("base"), {}).setdefault("views", []).append(name)
        else:
            groups.setdefault(name[:-4], {})["profile"] = name
    parts = []
    for base, group in sorted(groups.items()):
        name = group.get("profile")
        if name is None and group.get("views"):
            # A plate's edge views are plain rectangles; features on two views mean
            # a 3D part that a single extruded outline cannot represent.
            if sum(has_features(files[n]) for n in group["views"]) > 1:
                print(f"{base}: holes on more than one view; attach a STEP for this part.")
                continue
            # The face view has the largest outline; edge views are thin strips.
            name = max(group["views"], key=lambda n: outline_area(files[n]))
        if name is None:
            continue  # pocket files with no profile to cut them into
        parts.append(PartFile(base, name, merge_pockets(files[name], group.get("pockets", {}))))
    if len(parts) == 1:
        return [PartFile("", parts[0].filename, parts[0].content)]
    return parts


def split_quantity(total, count):
    """Each part's quantity when one ticket holds `count` different parts.

    "2 of each, 6 total" splits evenly; anything else is left for a person.
    """
    if total is None or count <= 0:
        return None
    if count == 1:
        return total
    return total // count if total % count == 0 else None
