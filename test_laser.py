import base64
import json
import os
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

import requests

import laser

READY, MAKING, POST = "Ready to Fabricate", "Manufacturing", "Post Processing"


def move(key, source, target):
    return dict(key=key, source=source, target=target)


class Moves(unittest.TestCase):
    def run_moves(self, moves, current, answers=None):
        calls = []

        def transition(key, target):
            calls.append((key, target))
            return (answers or {}).get((key, target), "moved")

        return laser.apply_moves(moves, current, transition), calls

    def test_forward_moves_go_through_in_order(self):
        results, calls = self.run_moves([move("HAR-1", READY, MAKING), move("HAR-1", MAKING, POST)], {"HAR-1": READY})
        self.assertEqual(results, ["moved", "moved"])
        self.assertEqual(calls, [("HAR-1", MAKING), ("HAR-1", POST)])

    def test_never_moves_backwards_or_sideways(self):
        results, calls = self.run_moves(
            [move("HAR-1", MAKING, READY), move("HAR-1", READY, POST), move("HAR-1", READY, "Done")], {"HAR-1": READY})
        self.assertEqual(results, ["skipped: not an allowed move"] * 3)
        self.assertEqual(calls, [])

    def test_ticket_must_still_be_in_the_source_status(self):
        results, calls = self.run_moves([move("HAR-1", READY, MAKING)], {"HAR-1": "Final Check"})
        self.assertEqual(results, ["skipped: ticket is in Final Check"])
        self.assertEqual(calls, [])

    def test_only_laser_cutter_tickets_and_real_keys(self):
        results, _ = self.run_moves([move("HAR-9", READY, MAKING), move("HAR-1) OR (1=1", READY, MAKING),
                                     move("HAR-1\n", READY, MAKING)], {})
        self.assertEqual(results, ["skipped: not a laser-cutter ticket", "skipped: not a ticket key",
                                   "skipped: not a ticket key"])

    def test_a_failed_move_does_not_advance_the_ticket(self):
        results, calls = self.run_moves([move("HAR-1", READY, MAKING), move("HAR-1", MAKING, POST)], {"HAR-1": READY},
                                        {("HAR-1", MAKING): "error: Jira HTTP 500"})
        self.assertEqual(results, ["error: Jira HTTP 500", "skipped: ticket is in Ready to Fabricate"])
        self.assertEqual(calls, [("HAR-1", MAKING)])

    def test_a_network_error_is_a_result_not_a_crash(self):
        def transition(key, target):
            raise requests.ConnectionError("down")

        results = laser.apply_moves([move("HAR-1", READY, MAKING), move("HAR-2", READY, MAKING)],
                                    {"HAR-1": READY, "HAR-2": READY}, transition)
        self.assertEqual(results, ["error: ConnectionError"] * 2)

    def test_decode_caps_and_tolerates_junk_entries(self):
        raw = [move(f"HAR-{i}", READY, MAKING) for i in range(50)] + ["junk"]
        moves = laser.decode_moves(base64.b64encode(json.dumps(raw).encode()).decode())
        self.assertEqual(len(moves), laser.MAX_MOVES)
        self.assertEqual(laser.decode_moves(base64.b64encode(b'["x"]').decode()), [{}])
        with self.assertRaises(ValueError):
            laser.decode_moves(base64.b64encode(b'{"a": 1}').decode())

    def test_valid_keys_only_reach_the_jql(self):
        self.assertEqual(laser.valid_keys([move("HAR-2", 0, 0), move("x) OR key is not EMPTY", 0, 0), {}]), ["HAR-2"])


class FakeSession:
    def __init__(self, pages, files=None):
        self.pages, self.files, self.urls = pages, files or {}, []

    def get(self, url, params=None, **_):
        self.urls.append(url)
        if url.endswith("/rest/api/2/search"):
            body = self.pages[params["startAt"] // 100]
            return NS(status_code=200, json=lambda: body)
        content = self.files.get(url)
        return NS(status_code=200 if content is not None else 404, content=content)


def issue(key, attachments=(), parent=None):
    return dict(key=key, fields=dict(
        summary=f"{key} part", status=dict(name=READY), customfield_10202=dict(value="Wood"),
        customfield_10207=dict(value="6 mm"), customfield_10206=2, updated="2026-12-16", attachment=list(attachments),
        priority=dict(name="High"), duedate=None, parent=parent))


def attachment(id_, name, content, size=None):
    return dict(id=id_, filename=name, content=f"https://jira.example/att/{id_}", size=len(content) if size is None else size)


class QueueTests(unittest.TestCase):
    def queue(self, issues, files=None, known=()):
        session = FakeSession([dict(startAt=0, total=len(issues), issues=issues)], files)
        return laser.Queue("https://jira.example", session, known), session

    def test_sends_new_files_and_skips_ones_the_laptop_has(self):
        files = {"https://jira.example/att/1": b"dxf-new", "https://jira.example/att/2": b"dxf-old"}
        q, session = self.queue([issue("HAR-1", [attachment(1, "a.dxf", b"dxf-new"), attachment(2, "b.DXF", b"dxf-old")],
                                       parent=dict(key="HAR-100", fields=dict(summary="Intake")))], files, known={"2"})
        (row,) = q.tickets()
        self.assertEqual(row["files"], [dict(id="1", name="a.dxf", data=base64.b64encode(b"dxf-new").decode()),
                                        dict(id="2", name="b.DXF")])
        self.assertEqual(row["epic"], dict(key="HAR-100", name="Intake"))
        self.assertEqual((row["material"], row["thickness"], row["qty"]), ("Wood", "6 mm", 2))
        self.assertNotIn("https://jira.example/att/2", session.urls)

    def test_a_missing_picture_never_blocks_the_queue(self):
        q, _ = self.queue([issue("HAR-1", [attachment(3, "photo.png", b"png")])])
        self.assertIsNone(q.tickets()[0]["image"])

    def test_a_truncated_dxf_fails_the_sync(self):
        q, _ = self.queue([issue("HAR-1", [attachment(1, "a.dxf", b"dx", size=99)])], {"https://jira.example/att/1": b"dx"})
        with self.assertRaises(RuntimeError):
            q.tickets()

    def test_never_follows_an_attachment_to_another_host(self):
        bad = dict(id=1, filename="a.dxf", content="https://evil.example/a.dxf", size=3)
        q, _ = self.queue([issue("HAR-1", [bad])])
        with self.assertRaises(ValueError):
            q.tickets()


class SshWrapper(unittest.TestCase):
    """laser-ssh refuses anything but attachment ids or "move <base64>" before touching docker."""

    def refused(self, request):
        script = Path(__file__).with_name("laser-ssh")
        result = subprocess.run(["sh", str(script)], env={**os.environ, "SSH_ORIGINAL_COMMAND": request},
                                capture_output=True, timeout=10)
        return result.returncode == 2

    def test_refuses_shell_tricks(self):
        for request in ["1,2; rm -rf ~", "$(id)", "move ", "move abc;id", "move abc def", "queue", "1\n2"]:
            with self.subTest(request=request):
                self.assertTrue(self.refused(request))


if __name__ == "__main__":
    unittest.main()
