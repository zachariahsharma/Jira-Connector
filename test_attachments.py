import unittest

from attachments import choose_part_files, merge_pockets, outline_area, split_quantity


def dxf(*entities):
    return ("0\nSECTION\n2\nHEADER\n9\n$MEASUREMENT\n70\n1\n0\nENDSEC\n"
            "0\nSECTION\n2\nENTITIES\n" + "".join(entities) + "0\nENDSEC\n0\nEOF\n").encode()


def line(x0, y0, x1, y1, layer="0"):
    return f"0\nLINE\n8\n{layer}\n10\n{x0}\n20\n{y0}\n11\n{x1}\n21\n{y1}\n"


def circle(x, y, r, layer):
    return f"0\nCIRCLE\n8\n{layer}\n10\n{x}\n20\n{y}\n40\n{r}\n"


FACE = dxf(line(0, 0, 254, 0), line(254, 0, 254, 152), line(254, 152, 0, 152), line(0, 152, 0, 0))
EDGE = dxf(line(0, 0, 254, 0), line(254, 0, 254, 3), line(254, 3, 0, 3), line(0, 3, 0, 0))


class ChooseTests(unittest.TestCase):
    def test_step_wins_over_dxf(self):
        files = {"VR27P-1104A.step": b"ISO-10303-21;", "VR27P-1104A_TOP.dxf": FACE, "img.png": b""}
        self.assertEqual([p.filename for p in choose_part_files(files)], ["VR27P-1104A.step"])

    def test_single_profile_dxf(self):
        files = {"VR26P-5216A.dxf": FACE, "VR26P-5216A.png": b"", "VR26P-5216A_drawings.pdf": b""}
        (part,) = choose_part_files(files)
        self.assertEqual((part.label, part.filename, part.content), ("", "VR26P-5216A.dxf", FACE))

    def test_largest_view_is_the_plate_face(self):
        files = {"P_FRONT.dxf": EDGE, "P_RIGHT.dxf": FACE, "P_TOP.dxf": EDGE}
        self.assertEqual([p.filename for p in choose_part_files(files)], ["P_RIGHT.dxf"])

    def test_features_on_several_views_is_not_a_flat_plate(self):
        # A 1x1 block or a box tube drilled on two faces (HAR-2089, HAR-2087).
        drilled = dxf(line(0, 0, 254, 0), line(254, 0, 254, 25), line(254, 25, 0, 25), line(0, 25, 0, 0), circle(10, 10, 3, "0"))
        files = {"P_FRONT.dxf": drilled, "P_RIGHT.dxf": EDGE, "P_TOP.dxf": drilled}
        self.assertEqual(choose_part_files(files), [])

    def test_face_with_holes_and_plain_edge_views_is_a_plate(self):
        face = dxf(line(0, 0, 254, 0), line(254, 0, 254, 152), line(254, 152, 0, 152), line(0, 152, 0, 0), circle(10, 10, 3, "0"))
        files = {"P_FRONT.dxf": EDGE, "P_RIGHT.dxf": face, "P_TOP.dxf": EDGE}
        self.assertEqual([p.filename for p in choose_part_files(files)], ["P_RIGHT.dxf"])

    def test_pockets_merge_into_profile_on_depth_layers(self):
        pocket = dxf(circle(10, 10, 3, "0"))
        files = {"P.dxf": FACE, "P_POCKET_0.250.dxf": pocket, "P_POCKET_0.125.dxf": pocket}
        (part,) = choose_part_files(files)
        text = part.content.decode()
        self.assertIn("8\nPOCKET_0.125\n", text)
        self.assertIn("8\nPOCKET_0.250\n", text)
        self.assertLess(text.index("POCKET_0.125"), text.index("POCKET_0.250"))
        self.assertTrue(text.rstrip().endswith("EOF"))

    def test_several_unrelated_dxfs_become_several_parts(self):
        files = {"support - Flat pattern of Part 1 (1).dxf": FACE, "support - Flat pattern of Part 2 (1).dxf": EDGE}
        parts = choose_part_files(files)
        self.assertEqual([p.label for p in parts], ["support - Flat pattern of Part 1 (1)", "support - Flat pattern of Part 2 (1)"])

    def test_nothing_usable(self):
        self.assertEqual(choose_part_files({"a.png": b"", "b.pdf": b""}), [])
        self.assertEqual(choose_part_files({"P_POCKET_0.1.dxf": FACE}), [])

    def test_outline_area_handles_garbage(self):
        self.assertEqual(outline_area(b"not a dxf"), 0.0)
        self.assertGreater(outline_area(FACE), outline_area(EDGE))

    def test_merge_without_pockets_is_identity(self):
        self.assertEqual(merge_pockets(FACE, {}), FACE)


class QuantityTests(unittest.TestCase):
    def test_even_split_and_ambiguous_totals(self):
        self.assertEqual(split_quantity(6, 3), 2)
        self.assertEqual(split_quantity(4, 1), 4)
        self.assertIsNone(split_quantity(5, 3))
        self.assertIsNone(split_quantity(None, 2))


if __name__ == "__main__":
    unittest.main()
