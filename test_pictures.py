import importlib
import sys
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from attachments import MAX_PICTURE_BYTES, choose_picture


def att(name, created="", size=1000, mime=None, id=None, content=b"png"):
    return NS(filename=name, created=created, size=size, mimeType=mime, id=id or name, get=lambda: content)


class ChoosePicture(unittest.TestCase):
    def test_takes_png_jpeg_and_webp_only(self):
        self.assertIsNone(choose_picture("VR27P-1101A tube", [att("VR27P-1101A.step"), att("VR27P-1101A.dxf"), att("notes.pdf")]))
        for name in ("a.png", "a.JPG", "a.jpeg", "a.webp"):
            self.assertEqual(choose_picture("tube", [att(name)]).filename, name)

    def test_knows_a_pasted_picture_by_its_type(self):
        self.assertEqual(choose_picture("tube", [att("clipboard", mime="image/png")]).filename, "clipboard")

    def test_skips_pictures_too_big_for_autocam(self):
        self.assertIsNone(choose_picture("tube", [att("huge.png", size=MAX_PICTURE_BYTES + 1)]))

    def test_prefers_the_part_numbers_picture_then_the_newest(self):
        files = [
            att("image-20261201-100000.png", created="2026-12-01"),
            att("VR27P-1101A_iso.png", created="2026-11-01"),
            att("image-20261210-100000.png", created="2026-12-10"),
        ]
        self.assertEqual(choose_picture("VR27P-1101A Front tube", files).filename, "VR27P-1101A_iso.png")
        self.assertEqual(choose_picture("VR27P-9999A Other tube", files).filename, "image-20261210-100000.png")


class RenderNotDrawing(unittest.TestCase):
    def test_takes_the_render_over_the_drawing_views(self):
        same = "2026-12-18T02:31"
        files = [
            att("VR26P-2006A_drawing_FRONT.png", created=same),
            att("VR26P-2006A_drawing_RIGHT.png", created=same),
            att("VR26P-2006A_drawing_TOP.png", created=same),
            att("VR26P-2006A.png", created=same),
            att("VR26P-2006A.step", created=same),
        ]
        self.assertEqual(choose_picture('VR26P-2006A Tube 2"x1"x22"', files).filename, "VR26P-2006A.png")

    def test_never_uses_a_drawing(self):
        files = [att("VR26P-2006A_drawing_FRONT.png"), att("VR26P-2006A_drawings.png")]
        self.assertIsNone(choose_picture("VR26P-2006A Tube", files))

    def test_the_render_beats_a_newer_picture(self):
        files = [att("VR26P-2006A.png", created="2026-12-01"), att("image-20261210-100000.png", created="2026-12-10")]
        self.assertEqual(choose_picture("VR26P-2006A Tube", files).filename, "VR26P-2006A.png")


class Response(NS):
    def close(self):
        pass

    @property
    def ok(self):
        return 200 <= self.status_code < 300


def response(status, json=False):
    return Response(status_code=status, headers={"Content-Type": "application/json" if json else "text/html"}, text="")


class Session:
    """Answers GET and PUT on a tube's picture like AutoCAM does, or like an older AutoCAM."""

    def __init__(self, pictures=None, supported=True):
        self.pictures = dict(pictures or {})
        self.supported = supported
        self.puts = []

    def get(self, url, **kw):
        tube = int(url.rstrip("/").split("/")[-2])
        if not self.supported:
            return response(404)
        return response(200) if tube in self.pictures else response(404, json=True)

    def put(self, url, files=None, **kw):
        tube = int(url.rstrip("/").split("/")[-2])
        if not self.supported:
            return response(404)
        self.puts.append((tube, files["image"][0]))
        self.pictures[tube] = files["image"][1]
        return response(204)


def connector():
    """JiraConnector without Jira: its module connects on import."""
    with mock.patch("jira.JIRA"):
        sys.modules.pop("JiraConnector", None)
        module = importlib.import_module("JiraConnector")
    module.BASE_URL = "http://autocam.test"
    return module


class SyncTubePicture(unittest.TestCase):
    def setUp(self):
        self.c = connector()

    def test_gives_a_tube_without_a_picture_the_tickets(self):
        self.c.session = Session()
        self.c.syncTubePicture(7, "VR-1", att("VR-1.png"))
        self.assertEqual(self.c.session.puts, [(7, "VR-1.png")])
        # Once sent, the same picture isn't sent again on the next pass.
        self.c.syncTubePicture(7, "VR-1", att("VR-1.png"))
        self.assertEqual(len(self.c.session.puts), 1)

    def test_leaves_a_picture_the_tube_already_has(self):
        self.c.session = Session(pictures={7: b"by hand"})
        self.c.syncTubePicture(7, "VR-1", att("VR-1.png"))
        self.assertEqual(self.c.session.puts, [])

    def test_sends_a_new_picture_attached_while_running(self):
        self.c.session = Session()
        self.c.syncTubePicture(7, "VR-1", att("old.png", id="1"))
        self.c.syncTubePicture(7, "VR-1", att("new.png", id="2"))
        self.assertEqual(self.c.session.puts, [(7, "old.png"), (7, "new.png")])

    def test_an_older_autocam_is_left_alone(self):
        self.c.session = Session(supported=False)
        self.c.syncTubePicture(7, "VR-1", att("VR-1.png"))
        self.c.syncTubePicture(8, "VR-2", att("VR-2.png"))
        self.assertFalse(self.c.pictures_supported)
        self.assertEqual(self.c.session.puts, [])

    def test_no_picture_does_nothing(self):
        self.c.session = Session()
        self.c.syncTubePicture(7, "VR-1", None)
        self.assertEqual(self.c.session.puts, [])


if __name__ == "__main__":
    unittest.main()
