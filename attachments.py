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

A ticket is one part. When it carries several DXFs (a side view exported by
mistake, duplicate exports, extra flat patterns) the one with the largest
outline, compared in square inches, is the part; the rest are reported back.
"""

import re
from dataclasses import dataclass

# A part number such as VR25P-2215A: letters and digits, a dash, then digits.
PART_NUMBER = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]+\d+[A-Za-z]*-\d+[A-Za-z]*)(?![A-Za-z0-9])")
STEP_NAME = re.compile(r"\.(step|stp)$", re.I)
DXF_NAME = re.compile(r"\.dxf$", re.I)
POCKET_NAME = re.compile(r"^(?P<base>.+?)_POCKET_(?P<depth>\d*\.?\d+)\.dxf$", re.I)
VIEW_NAME = re.compile(r"^(?P<base>.+?)_(?P<view>FRONT|BACK|TOP|BOTTOM|LEFT|RIGHT)\.dxf$", re.I)
COORD_CODES = {"10", "20", "11", "21"}
# Inches per drawing unit for the DXF $INSUNITS codes AutoCAM parts use.
INSUNITS = {1: 1.0, 2: 12.0, 4: 1 / 25.4, 5: 1 / 2.54, 6: 1 / 0.0254}
# A drawing with no units wider than this is in mm; no robot plate is 60 inches.
UNITLESS_MM_THRESHOLD = 60.0


def part_number(text):
    """The first part number in a ticket summary or file name, upper case; None if it has none."""
    match = PART_NUMBER.search(text or "")
    return match.group(1).upper() if match else None


def current_attachments(summary, attachments):
    """(the attachments of the part's current number, a note about the choice or None).

    Jira can't delete attachments, so a renumbered part's ticket can carry files
    under its old number as well as its new one. Files with the ticket's own
    number win. With none of those, files that all share one other number are
    the part renumbered after they were attached: they're used as normal. With
    several other numbers, the most recently attached number's files are used.
    Files with no part number are only used when no file has one.
    """
    by_number = {}
    for attachment in attachments:
        number = part_number(attachment.filename)
        if number:
            by_number.setdefault(number, []).append(attachment)
    if not by_number:
        return list(attachments), None
    wanted = part_number(summary)
    if wanted in by_number:
        chosen, note = wanted, None
    elif len(by_number) == 1:
        chosen = next(iter(by_number))
        note = f"files are all {chosen}, not {wanted}; using them (the part was renumbered)" if wanted else None
    else:
        chosen = max(by_number, key=lambda n: max(str(getattr(a, "created", "") or "") for a in by_number[n]))
        others = ", ".join(sorted(n for n in by_number if n != chosen))
        note = f"no files are {wanted}; using {chosen}, the newest attached (passed over {others})"
    skipped = [n for n in by_number if n != chosen]
    if wanted in by_number and skipped:
        note = f"using its {wanted} files; passed over {', '.join(sorted(skipped))}"
    return by_number[chosen], note


@dataclass(frozen=True)
class PartFile:
    """One AutoCAM part to create from a ticket."""

    label: str  # always "": a ticket is one part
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


def outline_extents(content):
    """Width and height of a DXF's entities, in drawing units; (0, 0) if unreadable."""
    try:
        _, body, _ = split_entities(content.decode("latin-1"))
    except ValueError:
        return 0.0, 0.0
    xs, ys = [], []
    for i in range(0, len(body) - 1, 2):
        code, value = body[i].strip(), body[i + 1].strip()
        if code in COORD_CODES:
            try:
                (xs if code in ("10", "11") else ys).append(float(value))
            except ValueError:
                continue
    if not xs or not ys:
        return 0.0, 0.0
    return max(xs) - min(xs), max(ys) - min(ys)


def outline_area(content):
    """Bounding-box area of a DXF's entities, in drawing units; 0 if unreadable."""
    width, height = outline_extents(content)
    return width * height


def header_values(content):
    """{"$NAME": value} for the first value of each HEADER variable."""
    lines = content.decode("latin-1").replace("\r\n", "\n").split("\n")
    values = {}
    for i in range(0, len(lines) - 3, 2):
        code, value = lines[i].strip(), lines[i + 1].strip()
        if code == "0" and value == "ENDSEC" and values:
            break
        if code == "9":
            values[value] = lines[i + 3].strip()
    return values


def inches_per_unit(content, extent):
    """Drawing-unit scale, the same way the Fusion runner reads it."""
    values = header_values(content)
    try:
        insunits = int(float(values.get("$INSUNITS", "0") or 0))
    except ValueError:
        insunits = 0
    if insunits in INSUNITS:
        return INSUNITS[insunits]
    if "$MEASUREMENT" in values:
        return 1 / 25.4 if values["$MEASUREMENT"] == "1" else 1.0
    return 1 / 25.4 if extent > UNITLESS_MM_THRESHOLD else 1.0


def outline_area_in2(content):
    """Bounding-box area in square inches, so mm and inch exports compare fairly."""
    width, height = outline_extents(content)
    scale = inches_per_unit(content, max(width, height))
    return width * height * scale * scale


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


def candidate_parts(files):
    """Every part the ticket's DXFs could be: one per profile, view set or STEP."""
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
        parts.append(PartFile("", name, merge_pockets(files[name], group.get("pockets", {}))))
    return parts


def choose_part(files):
    """(the ticket's one PartFile or None, filenames of the other candidates)."""
    parts = candidate_parts(files)
    if not parts:
        return None, []
    # Largest face wins; ties go to the first filename so the pick never flips.
    best = max(enumerate(parts), key=lambda item: (round(outline_area_in2(files[item[1].filename]), 6), -item[0]))[1]
    return best, [p.filename for p in parts if p is not best]


def choose_part_files(files):
    """[the ticket's one PartFile], or [] when nothing on it can be cut."""
    part, _ = choose_part(files)
    return [part] if part else []


# Pictures AutoCAM shows on a box tube's card.
PICTURE_NAME = re.compile(r"\.(png|jpe?g|webp)$", re.I)
PICTURE_TYPES = ("image/png", "image/jpeg", "image/webp")
MAX_PICTURE_BYTES = 8 * 1024 * 1024
# Drawing sheets exported beside the render: "<PN>_drawing_FRONT.png", "<PN>_drawings.png".
DRAWING_PICTURE = re.compile(r"[_-]drawings?(?:[_.-]|$)", re.I)


def choose_picture(summary, attachments):
    """The ticket's picture for its AutoCAM card, or None.

    Any PNG, JPEG or WebP attachment of at most 8 MB, including ones pasted
    into the ticket (named like image-20250101-120000.png). The CAD export
    attaches a render named exactly for the part ("<PN>.png") beside its
    drawing views ("<PN>_drawing_FRONT.png"): the render wins, drawings are
    never used. Otherwise one named with the part number, else the newest.
    """
    pictures = [
        a
        for a in attachments
        if (PICTURE_NAME.search(a.filename or "") or getattr(a, "mimeType", None) in PICTURE_TYPES)
        and (getattr(a, "size", None) or 0) <= MAX_PICTURE_BYTES
        and not DRAWING_PICTURE.search(a.filename or "")
    ]
    if not pictures:
        return None
    wanted = part_number(summary)
    newest = lambda a: str(getattr(a, "created", "") or "")
    render = [a for a in pictures if wanted and PICTURE_NAME.sub("", a.filename or "").upper() == wanted]
    named = [a for a in pictures if wanted and part_number(a.filename) == wanted]
    return max(render or named or pictures, key=newest)


# A plate seen edge-on is only as thick as its sheet; a box tube is at least
# this wide (inches) from every side.
MIN_TUBE_SECTION = 0.5


def view_widths(files):
    """Each view DXF's narrower side in inches, for {filename: bytes} of _FRONT/_TOP/... views."""
    widths = []
    for name, content in files.items():
        if not VIEW_NAME.match(name):
            continue
        width, height = outline_extents(content)
        if width <= 0 or height <= 0:
            continue
        widths.append(min(width, height) * inches_per_unit(content, max(width, height)))
    return widths


def looks_like_tube(files, thickness=None):
    """True when a ticket's view DXFs show a tube, not a flat plate.

    The CAD export attaches views of every part. A plate's edge views are thin
    strips its sheet thickness wide; a tube is at least half an inch across
    from every side, well over the wall thickness in its Thickness field.
    """
    widths = view_widths(files)
    if len(widths) < 2:
        return False
    thinnest = min(widths)
    limit = max(MIN_TUBE_SECTION, 3 * thickness) if thickness else MIN_TUBE_SECTION
    return thinnest >= limit
