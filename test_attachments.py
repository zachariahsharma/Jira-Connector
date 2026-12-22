import unittest

from attachments import choose_part, choose_part_files, merge_pockets, outline_area, outline_area_in2


def dxf(*entities, header="9\n$MEASUREMENT\n70\n1\n"):
    return ("0\nSECTION\n2\nHEADER\n" + header + "0\nENDSEC\n"
            "0\nSECTION\n2\nENTITIES\n" + "".join(entities) + "0\nENDSEC\n0\nEOF\n").encode()


def rect(w, h, **kw):
    return dxf(line(0, 0, w, 0), line(w, 0, w, h), line(w, h, 0, h), line(0, h, 0, 0), **kw)


INCHES = "9\n$INSUNITS\n70\n1\n"
MM = "9\n$INSUNITS\n70\n4\n"
UNITLESS = ""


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

    def test_one_ticket_is_one_part_the_largest_face(self):
        # A side view exported by mistake next to the face: only the face is cut.
        files = {"support - Flat pattern of Part 1 (1).dxf": EDGE, "support - Flat pattern of Part 2 (1).dxf": FACE}
        (part,) = choose_part_files(files)
        self.assertEqual((part.label, part.filename), ("", "support - Flat pattern of Part 2 (1).dxf"))

    def test_duplicate_exports_make_one_part(self):
        files = {"VP26-1100A - Gearbox Plate.dxf": FACE, "VP26-1100A Gearbox Plate.dxf": FACE}
        self.assertEqual(len(choose_part_files(files)), 1)

    def test_areas_compare_in_inches_across_units(self):
        # 100 x 50 mm is 7.75 sq in; 3 x 3 in is 9 sq in, so the inch file is bigger.
        files = {"a.dxf": rect(100, 50, header=MM), "b.dxf": rect(3, 3, header=INCHES)}
        self.assertEqual(choose_part_files(files)[0].filename, "b.dxf")

    def test_unitless_large_drawings_read_as_mm(self):
        self.assertAlmostEqual(outline_area_in2(rect(254, 254, header=UNITLESS)), 100.0, places=3)
        self.assertAlmostEqual(outline_area_in2(rect(10, 10, header=UNITLESS)), 100.0, places=3)

    def test_choose_part_reports_what_it_skipped(self):
        files = {"face.dxf": FACE, "edge.dxf": EDGE, "notes.pdf": b""}
        part, skipped = choose_part(files)
        self.assertEqual((part.filename, skipped), ("face.dxf", ["edge.dxf"]))
        self.assertEqual(choose_part({"face.dxf": FACE}), (choose_part_files({"face.dxf": FACE})[0], []))

    def test_views_of_one_part_are_not_reported_as_skipped_parts(self):
        part, skipped = choose_part({"P_FRONT.dxf": EDGE, "P_RIGHT.dxf": FACE})
        self.assertEqual((part.filename, skipped), ("P_RIGHT.dxf", []))

    def test_nothing_usable(self):
        self.assertEqual(choose_part_files({"a.png": b"", "b.pdf": b""}), [])
        self.assertEqual(choose_part_files({"P_POCKET_0.1.dxf": FACE}), [])

    def test_outline_area_handles_garbage(self):
        self.assertEqual(outline_area(b"not a dxf"), 0.0)
        self.assertGreater(outline_area(FACE), outline_area(EDGE))

    def test_merge_without_pockets_is_identity(self):
        self.assertEqual(merge_pockets(FACE, {}), FACE)


if __name__ == "__main__":
    unittest.main()


class TubeShapeTests(unittest.TestCase):
    """View sizes (mm) taken from real tickets."""

    def views(self, **sizes):
        return {f"P_{view}.dxf": rect(w, h, header=MM) for view, (w, h) in sizes.items()}

    def test_a_1x1_spacer_is_a_tube(self):
        from attachments import looks_like_tube
        files = self.views(FRONT=(63.5, 25.4), RIGHT=(25.4, 25.4), TOP=(63.5, 25.4))
        self.assertTrue(looks_like_tube(files, 0.125))

    def test_a_chassis_tube_without_tube_in_its_title_is_a_tube(self):
        from attachments import looks_like_tube
        files = self.views(BACK=(495.3, 50.8), FRONT=(459.74, 50.8), RIGHT=(24.653, 50.8), TOP=(507.083, 50.8))
        self.assertTrue(looks_like_tube(files, 0.125))

    def test_a_plate_exported_as_views_is_not(self):
        from attachments import looks_like_tube
        files = self.views(TOP=(254, 152), FRONT=(254, 3.175), RIGHT=(152, 3.175))
        self.assertFalse(looks_like_tube(files, 0.125))

    def test_a_thick_wood_plate_is_not(self):
        from attachments import looks_like_tube
        files = self.views(TOP=(270, 254), FRONT=(270, 12.7), RIGHT=(254, 12.7))
        self.assertFalse(looks_like_tube(files, 0.5))

    def test_one_view_or_a_plain_profile_decides_nothing(self):
        from attachments import looks_like_tube
        self.assertFalse(looks_like_tube(self.views(TOP=(63.5, 25.4)), 0.125))
        self.assertFalse(looks_like_tube({"P.dxf": rect(63.5, 25.4, header=MM), "Q.dxf": rect(25.4, 25.4, header=MM)}, 0.125))
