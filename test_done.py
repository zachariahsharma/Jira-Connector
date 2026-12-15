import unittest
from types import SimpleNamespace as NS

from attachments import current_attachments, part_number
from done import closest_user, done_tickets, name_score


def att(name, created=""):
    return NS(filename=name, created=created)


class CurrentAttachments(unittest.TestCase):
    def names(self, summary, files):
        kept, note = current_attachments(summary, files)
        return sorted(a.filename for a in kept), note

    def test_reads_part_numbers(self):
        self.assertEqual(part_number("VR25P-2215A Score Mech Mount Support"), "VR25P-2215A")
        self.assertEqual(part_number("VR25P-1115A_drawing_BACK.png"), "VR25P-1115A")
        self.assertEqual(part_number("vr27p-1101a.step"), "VR27P-1101A")
        self.assertIsNone(part_number("cartvertanglesupport - Flat pattern of Part 2 (1).dxf"))

    def test_matching_number_wins_over_old_files(self):
        files = [att("VR25P-1115A.dxf", "2026-01-01"), att("VR25P-2215A.dxf", "2026-01-02"), att("VR25P-1115A.step", "2026-01-03")]
        names, note = self.names("VR25P-2215A Score Mech Mount Support", files)
        self.assertEqual(names, ["VR25P-2215A.dxf"])
        self.assertIn("passed over VR25P-1115A", note)

    def test_renumbered_part_with_one_number_is_used_as_normal(self):
        files = [att("VR25P-1115A.dxf"), att("VR25P-1115A.png"), att("VR25P-1115A_drawings.pdf")]
        names, note = self.names("VR25P-2215A Score Mech Mount Support", files)
        self.assertEqual(names, ["VR25P-1115A.dxf", "VR25P-1115A.png", "VR25P-1115A_drawings.pdf"])
        self.assertIn("renumbered", note)

    def test_several_other_numbers_use_the_newest(self):
        files = [att("VR25P-1115A.dxf", "2026-01-01T10:00"), att("VR25P-2115A.dxf", "2026-02-01T10:00")]
        names, note = self.names("VR25P-2215A Score Mech Mount Support", files)
        self.assertEqual(names, ["VR25P-2115A.dxf"])
        self.assertIn("newest", note)

    def test_unnumbered_files_unchanged(self):
        files = [att("Flat pattern of Part 1.dxf"), att("Flat pattern of Part 2.dxf")]
        names, note = self.names("Cart vert supports v2", files)
        self.assertEqual(len(names), 2)
        self.assertIsNone(note)

    def test_unnumbered_files_dropped_when_numbered_ones_exist(self):
        files = [att("VR25P-2215A.dxf"), att("sketch.dxf")]
        names, _ = self.names("VR25P-2215A Plate", files)
        self.assertEqual(names, ["VR25P-2215A.dxf"])


def deletion(parts, tickets, who="Zach Sharma", restored=None):
    return {
        "parts": [{"ticket": t, "made": n} for t, n in parts],
        "tickets": [{"ticket": t, "done": d} for t, d in tickets],
        "deleted_by_name": who,
        "restored_at": restored,
    }


class DoneTickets(unittest.TestCase):
    def test_made_full_quantity_even_with_stale_parts_left(self):
        rows = [deletion([("HAR-2181", 2), ("HAR-2181", 2)], [("HAR-2181", False)])]
        self.assertEqual(done_tickets(rows, {"HAR-2181"}, {"HAR-2181": 2}), {"HAR-2181": "Zach Sharma"})

    def test_partly_made_is_not_done(self):
        rows = [deletion([("HAR-1", 1)], [("HAR-1", False)])]
        self.assertEqual(done_tickets(rows, {"HAR-1"}, {"HAR-1": 3}), {})

    def test_marked_done_and_nothing_left(self):
        rows = [deletion([("HAR-1", 1)], [("HAR-1", True)])]
        self.assertEqual(done_tickets(rows, set(), {"HAR-1": 5}), {"HAR-1": "Zach Sharma"})

    def test_marked_done_but_a_part_came_back(self):
        rows = [deletion([("HAR-1", 1)], [("HAR-1", True)])]
        self.assertEqual(done_tickets(rows, {"HAR-1"}, {"HAR-1": 5}), {})

    def test_restored_sheets_dont_count(self):
        rows = [deletion([("HAR-1", 4)], [("HAR-1", True)], restored="2026-12-15T00:00:00Z")]
        self.assertEqual(done_tickets(rows, set(), {"HAR-1": 4}), {})

    def test_latest_deleter_gets_it(self):
        rows = [deletion([("HAR-1", 1)], [("HAR-1", False)], who="A"), deletion([("HAR-1", 1)], [("HAR-1", True)], who="B")]
        self.assertEqual(done_tickets(rows, set(), {"HAR-1": 2}), {"HAR-1": "B"})


class ClosestUser(unittest.TestCase):
    users = [NS(displayName="Zachariah Sharma", name="zsharma"), NS(displayName="Zoe Shah", name="zshah"), NS(displayName="Michael Chen", name="mchen")]

    def test_full_and_short_names(self):
        self.assertEqual(closest_user("Zachariah Sharma", self.users).name, "zsharma")
        self.assertEqual(closest_user("Zach Sharma", self.users).name, "zsharma")
        self.assertEqual(closest_user("sharma zachariah", self.users).name, "zsharma")
        self.assertEqual(closest_user("Mike Chen", self.users).name, "mchen")

    def test_nobody_close(self):
        self.assertIsNone(closest_user("Priya Natarajan", self.users))
        self.assertIsNone(closest_user("", self.users))

    def test_score_range(self):
        self.assertGreater(name_score("Zach Sharma", "Zachariah Sharma"), name_score("Zach Sharma", "Zoe Shah"))


if __name__ == "__main__":
    unittest.main()
