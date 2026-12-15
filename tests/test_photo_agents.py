from io import BytesIO
from datetime import date, datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from PIL import ExifTags, Image, TiffImagePlugin
from pyexiv2 import ImageData

from agent_store import AgentStore, PHOTO_PEOPLE_SYNC
from agent_worker import process_next, scan_agents
from media_dates import file_creation_year
from photo_agent import (
    PHOTO_KIND, PhotoGallery, PhotoOrganizer, embed_keywords, link_output, match_face, person_name, photo_decision, photo_settings,
    subject_categories, version,
)
from photo_image import capture_exif, open_photo_image, register_heif
from photo_locations import city_from_photo, photo_coordinates
from photo_videos import exiftool_path, run_exiftool, subjects, video_coordinates, video_metadata


class FakeFaces:
    def faces(self, data):
        if data.startswith(b"\xff\xd8") or data[4:8] == b"ftyp":
            with open_photo_image(data) as image:
                data = image.getexif()[270].encode("ascii")
        box = [0, 0, 0.5, 0.5]
        if data == b"Maya":
            return [(box, [1, 0])]
        if data == b"Jordan":
            return [(box, [0, 1])]
        if data == b"group":
            return [(box, [1, 0]), (box, [0, 1])]
        if data == b"Maya later":
            return [(box, [-0.98, 0.2])]
        if data == b"Unresolved":
            return [(box, [0.4, -0.9165])]
        return [(box, [-1, 0])]


def image_bytes(label, format="JPEG", gps=None, taken=None):
    image = Image.new("RGB", (8, 8), "green")
    image.getexif()[270] = label.decode("ascii")
    if gps is not None:
        image.getexif()[ExifTags.IFD.GPSInfo] = gps
    if taken is not None:
        image.getexif()[ExifTags.IFD.Exif] = {36867: taken}
    encoded = BytesIO()
    image.save(encoded, format, exif=image.getexif())
    return encoded.getvalue()


def keywords(path):
    with ImageData(path.read_bytes()) as image:
        return image.read_xmp()["Xmp.dc.subject"]


def gps_tags(latitude, north_south, longitude, east_west):
    rational = TiffImagePlugin.IFDRational
    tags = ExifTags.GPS
    return {
        tags.GPSLatitudeRef: north_south,
        tags.GPSLatitude: tuple(map(rational, latitude)),
        tags.GPSLongitudeRef: east_west,
        tags.GPSLongitude: tuple(map(rational, longitude)),
    }


class PhotoAgentTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.source = self.root / "incoming"
        self.source.mkdir()
        self.output = self.root / "sorted"
        self.year_output = self.output / str(file_creation_year(self.source.stat()))
        self.store = AgentStore(self.root / "agents.sqlite3")
        self.settings = photo_settings(str(self.source), str(self.output)) | {"visual_tags_since": 0}
        self.agent_id = self.store.create_agent(PHOTO_KIND, "Photos", self.settings)
        self.organizer = PhotoOrganizer(self.store)
        self.organizer.model = FakeFaces()
        self.templates = {PHOTO_KIND: self.organizer}
        self.organizer.gallery.enroll("Maya", b"Maya", self.organizer.model)
        self.organizer.gallery.enroll("Jordan", b"Jordan", self.organizer.model)

    def add_photo(self, data, name="test.jpg", *, gps=None, taken=None, modified=None, existing_tags=()):
        photo = self.source / name
        image = image_bytes(data, "BMP" if photo.suffix == ".bmp" else "JPEG", gps, taken)
        photo.write_bytes(embed_keywords(image, existing_tags) if existing_tags else image)
        older = modified if modified is not None else time.time() - 10
        os.utime(photo, (older, older))
        with patch("photo_agent.time.time", return_value=time.time() + 10):
            scan_agents(self.store, self.templates)
        return photo

    def process(self):
        return process_next(self.store, self.templates, [self.agent_id])

    def test_heif_import_keeps_originals_and_exports_gps_and_capture_time_in_jpeg(self):
        register_heif()
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True, "recycle_originals": True})
        image = Image.new("RGB", (48, 32), "green")
        exif = image.getexif()
        exif[270] = "Maya"
        exif[ExifTags.IFD.Exif] = {36867: "2009:01:02 03:04:05", 36881: "-07:00", 37521: "23"}
        exif[ExifTags.IFD.GPSInfo] = gps_tags((39, 44, 21), "N", (104, 59, 6), "W") | {
            ExifTags.GPS.GPSAltitudeRef: b"\x00", ExifTags.GPS.GPSAltitude: TiffImagePlugin.IFDRational(1600),
        }
        buffer = BytesIO()
        image.save(buffer, "HEIF", exif=exif)
        heic = buffer.getvalue()
        originals = {self.source / "camera.HEIC": heic,
                     self.source / "camera.heif": heic[:8] + b"mif1" + heic[12:]}
        for path, data in originals.items():
            path.write_bytes(data)
            modified = datetime(2010, 1, 2, 12).timestamp()
            os.utime(path, (modified, modified))
        with patch("photo_agent.time.time", return_value=time.time() + 10):
            scan_agents(self.store, self.templates)
        with patch("photo_agent.recycle_source") as recycle:
            for _ in range(4):
                self.assertTrue(self.process())
            self.assertFalse(self.process())
            recycle.assert_not_called()

        jobs = self.store.jobs(self.agent_id, ("done",))
        self.assertEqual(len(jobs), 2)
        for job in jobs:
            source = Path(job["item"])
            original = originals[source]
            copy, person_link = map(Path, job["result"]["outputs"])
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(copy.stat().st_mtime_ns, source.stat().st_mtime_ns)
            self.assertEqual(copy.parent, self.output / "2009" / "Locations" / "Denver, Colorado")
            self.assertEqual(person_link.parent, self.output / "2009" / "People" / "Maya")
            self.assertEqual(copy.suffix, ".jpg")
            self.assertTrue(copy.samefile(person_link))
            jpeg = copy.read_bytes()
            with Image.open(BytesIO(jpeg)) as decoded:
                self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(capture_exif(jpeg), capture_exif(original))
            self.assertEqual(capture_exif(jpeg)[0], ("2009:01:02 03:04:05", "-07:00", "23"))
            self.assertEqual(keywords(copy), ["Denver", "Colorado", "Maya"])

    def test_video_scan_copies_bytes_and_keeps_originals_with_photo_recycling_enabled(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"recycle_originals": True})
        self.organizer.model = None
        video = self.source / "clip.MP4"
        video.write_bytes(b"video data larger than the test photo limit")
        with (patch("photo_agent.time.time", return_value=time.time() + 10),
              patch("photo_agent.MAX_IMAGE_BYTES", 1), patch("photo_agent.FaceModels") as faces,
              patch("photo_videos.video_metadata", return_value={}),
              patch("photo_videos.exiftool_path", return_value="exiftool")):
            scan_agents(self.store, self.templates)
            self.assertTrue(self.process())
            scan_agents(self.store, self.templates)
            self.assertFalse(self.process())
            faces.assert_not_called()

        job, = self.store.jobs(self.agent_id, ("done",))
        copy = self.year_output / "Videos" / video.name
        self.assertEqual(job["result"]["outputs"], [str(copy)])
        self.assertEqual(copy.read_bytes(), video.read_bytes())

    def test_people_merge_combines_references_and_moves_only_verified_links(self):
        gallery = self.organizer.gallery
        gallery.enroll("Maya Smith", b"Maya older", self.organizer.model)
        year_root = self.output / "2009"
        locations = year_root / "Locations" / "Unknown"
        locations.mkdir(parents=True)
        people = year_root / "People"
        for name in ("Maya", "Maya Smith"):
            (people / name).mkdir(parents=True)

        first, second = locations / "first.jpg", locations / "second.jpg"
        first.write_bytes(image_bytes(b"Maya"))
        second.write_bytes(image_bytes(b"Maya later"))
        first_link = people / "Maya" / first.name
        first_alias_link = people / "Maya Smith" / first.name
        second_alias_link = people / "Maya Smith" / second.name
        for link, copy in ((first_link, first), (first_alias_link, first), (second_alias_link, second)):
            link.hardlink_to(copy)
        self.store.enqueue(self.agent_id, [("first", "v1"), ("second", "v1")])
        for paths in ((first, first_link, first_alias_link), (second, second_alias_link)):
            job = self.store.claim([self.agent_id])
            self.store.transition(job["id"], "running", "done", {"outputs": list(map(str, paths))})
        self.store.set_enabled(self.agent_id, False)

        gallery.update_person("maya", "Maya Jones", ["Maya J."])
        gallery.merge_people("maya", "maya smith")
        self.assertEqual(gallery.people(), {"Jordan": 1, "Maya Jones": 2})
        self.assertEqual(gallery.person_details()["maya"]["aliases"], ["Maya", "Maya J.", "Maya Smith"])
        result = gallery.apply_person_names({"tags": ["MAYA SMITH", "Maya J."]})
        self.assertEqual(result["tags"], ["Maya Jones"])
        self.assertEqual(result["person_aliases"], ["Maya", "Maya J.", "Maya Smith"])
        self.assertEqual(match_face([-0.98, 0.2], gallery.reference_snapshot()[1])["name"], "Maya Jones")
        with self.assertRaisesRegex(ValueError, "already belongs"):
            gallery.update_person("jordan", "Jordan", ["Maya Smith"])

        for _ in range(2):
            self.assertTrue(process_next(self.store, self.templates, []))
        self.assertEqual([path.name for path in people.iterdir()], ["Maya Jones"])
        for copy in (first, second):
            self.assertTrue((people / "Maya Jones" / copy.name).samefile(copy))
        for job in self.store.jobs(self.agent_id, ("done",)):
            if job["item"] != PHOTO_PEOPLE_SYNC:
                primary, link = map(Path, job["result"]["outputs"])
                self.assertTrue(link.samefile(primary))
                self.assertEqual(link.parent.name, "Maya Jones")

        self.store.set_enabled(self.agent_id, True)
        source = self.add_photo(b"Maya")
        self.assertTrue(self.process())
        pending, = self.store.jobs(self.agent_id, ("review",))
        decision = photo_decision(self.store.get_agent(self.agent_id), pending["result"], ["Maya J."])
        self.assertTrue(gallery.save_review(pending["id"], decision, {1: "Maya J."}, source.read_bytes()))
        self.assertTrue(self.process())
        exported, = [job for job in self.store.jobs(self.agent_id, ("done",)) if job["item"] == str(source)]
        copy, link = map(Path, exported["result"]["outputs"])
        self.assertEqual(link.parent.name, "Maya Jones")
        self.assertEqual(keywords(copy), ["Maya Jones", "Maya", "Maya J.", "Maya Smith"])

    def test_dated_name_changes_use_capture_date_within_the_same_year(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        self.add_photo(b"Maya", "existing.jpg", taken="2026:07:02 10:00:00")
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        existing = self.output / "2026" / "Locations" / "Unknown" / "existing.jpg"
        old_link = self.output / "2026" / "People" / "Maya" / existing.name
        original = existing.read_bytes()

        self.organizer.gallery.set_name_from_date("maya", "Maya Jones", date(2026, 6, 20), earlier="Maya")
        self.organizer.gallery.set_name_from_date("maya", "Maya Chen", date(2029, 1, 1))
        self.assertFalse(self.process())
        self.assertEqual(existing.read_bytes(), original)
        self.assertTrue(old_link.samefile(existing))
        self.assertEqual(self.organizer.gallery.apply_person_names({"tags": ["Maya Jones"], "year": 2025})["tags"],
                         ["Maya"])

        for capture, name, expected in (
            (date(2026, 6, 19), "Maya", ["Maya"]),
            (date(2026, 6, 20), "Maya Jones", ["Maya Jones", "Maya"]),
            (date(2026, 6, 21), "Maya Jones", ["Maya Jones", "Maya"]),
            (date(2029, 1, 2), "Maya Chen", ["Maya Chen", "Maya", "Maya Jones"]),
        ):
            with self.subTest(capture=capture):
                filename = f"new-{capture}.jpg"
                self.add_photo(b"Maya", filename, taken=f"{capture:%Y:%m:%d} 10:00:00")
                self.assertTrue(self.process())
                self.assertTrue(self.process())
                primary = self.output / str(capture.year) / "Locations" / "Unknown" / filename
                link = self.output / str(capture.year) / "People" / name / filename
                self.assertTrue(link.samefile(primary))
                self.assertEqual(keywords(primary), expected)
        self.assertIn(("Maya Chen", [1, 0]), self.organizer.gallery.reference_snapshot()[1])

    def test_name_uses_date_modified_when_capture_metadata_is_missing(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        self.organizer.gallery.set_name_from_date("maya", "Maya Jones", date(2026, 6, 20))
        self.add_photo(b"Maya", modified=datetime(2026, 6, 19, 12).timestamp())
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        self.assertTrue((self.output / "2026" / "People" / "Maya" / "test.jpg").is_file())

    def test_existing_year_boundary_migrates_once_and_can_be_moved(self):
        with self.store.connect() as db:
            db.execute("DROP TABLE shared_photo_name_dates")
            db.execute("""CREATE TABLE shared_photo_name_years (
                person_key TEXT NOT NULL REFERENCES shared_photo_people(name_key),
                first_year INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY (person_key, first_year))""")
            db.executemany("INSERT INTO shared_photo_name_years VALUES ('maya', ?, ?)",
                           [(1, "Maya"), (2026, "Maya Jones")])
            db.execute("UPDATE shared_photo_people SET name = 'Maya Jones' WHERE name_key = 'maya'")
        gallery = PhotoGallery(self.store)
        self.assertEqual(gallery.apply_person_names({"tags": ["Maya"], "capture_date": "2026-01-01"})["tags"],
                         ["Maya Jones"])
        gallery.set_name_from_date("maya", "Maya Jones", date(2026, 6, 20), replace_date="2026-01-01")
        reopened = PhotoGallery(self.store)
        prior = reopened.apply_person_names({"tags": ["Maya Jones"], "capture_date": "2026-01-01"})
        self.assertEqual(prior["tags"], ["Maya"])
        self.assertEqual(prior["person_aliases"], [])
        self.assertIn(("Maya Jones", [1, 0]), reopened.reference_snapshot()[1])

    def test_same_named_videos_keep_both_copies(self):
        for folder_name in ("first", "second"):
            folder = self.source / folder_name
            folder.mkdir()
            (folder / "clip.webm").write_bytes(folder_name.encode())
        with (patch("photo_agent.time.time", return_value=time.time() + 10),
              patch("photo_videos.exiftool_path", return_value=None)):
            scan_agents(self.store, self.templates)
            self.assertTrue(self.process())
            self.assertTrue(self.process())
        copies = list((self.year_output / "Videos").iterdir())
        self.assertEqual(len(copies), 2)
        self.assertEqual({copy.read_bytes() for copy in copies}, {b"first", b"second"})

    def test_video_gps_adds_city_and_state_to_actual_mp4(self):
        import cv2
        import numpy as np

        executable = exiftool_path()
        if not executable:
            self.skipTest("ExifTool is required for the MP4 integration test.")
        video = self.source / "café.mp4"
        gps_free = self.source / "plain.mp4"
        writer = cv2.VideoWriter(str(gps_free), cv2.VideoWriter_fourcc(*"mp4v"), 5, (32, 32))
        self.assertTrue(writer.isOpened())
        writer.write(np.full((32, 32, 3), 80, dtype=np.uint8))
        writer.release()
        run_exiftool(executable, ["-o", str(video), "-Keys:GPSCoordinates=39.7392, -104.9849",
                                  "-XMP-dc:Subject=Holiday", "-Keys:CreationDate=2011:08:01 03:04:05", str(gps_free)])
        source_bytes = video.read_bytes()
        with patch("photo_agent.time.time", return_value=time.time() + 10):
            scan_agents(self.store, self.templates)
        self.assertTrue(self.process())
        self.assertTrue(self.process())

        copy = self.output / "2011" / "Videos" / video.name
        copy_metadata = video_metadata(executable, copy)
        self.assertEqual(set(subjects(copy_metadata)), {"Holiday", "Denver", "Colorado"})
        self.assertEqual(video_coordinates(copy_metadata), (39.7392, -104.9849))
        self.assertEqual(video.read_bytes(), source_bytes)
        plain_copy = self.year_output / "Videos" / gps_free.name
        self.assertEqual(plain_copy.read_bytes(), gps_free.read_bytes())
        self.assertEqual(list((self.output / "2011" / "Locations").iterdir()), [])

        # The MP4 media payload should survive the metadata edit byte for byte.
        def media_payload(data):
            offset = data.index(b"mdat")
            length = int.from_bytes(data[offset - 4:offset], "big")
            return data[offset + 4:offset - 4 + length]

        self.assertEqual(media_payload(copy.read_bytes()), media_payload(source_bytes))

    def test_approval_survives_restart_and_copies_group_to_each_person(self):
        photo = self.add_photo(b"group")
        source_bytes = photo.read_bytes()
        self.assertTrue(self.process())
        self.assertFalse(self.output.exists())
        job, = self.store.jobs(self.agent_id, ("review",))
        result = job["result"] | {"tags": ["Jordan", "Maya"]}
        self.assertTrue(self.store.transition(job["id"], "review", "queued", result))
        self.assertFalse(self.store.transition(job["id"], "review", "queued", result))

        # Interrupt between claiming the approved action and executing it.
        self.store.claim([self.agent_id])
        self.store = AgentStore(self.store.path)
        self.store.recover()
        self.assertTrue(self.process())
        self.assertFalse(self.process())
        job, = self.store.jobs(self.agent_id, ("done",))
        self.assertEqual(photo.read_bytes(), source_bytes)
        for name in ("Jordan", "Maya"):
            copy, = (self.year_output / "People" / name).glob("*.jpg")
            self.assertEqual(keywords(copy), ["Jordan", "Maya"])
            self.assertFalse(copy.with_suffix(".xmp").exists())
        self.assertEqual(len(job["result"]["outputs"]), 3)
        with patch("photo_agent.time.time", return_value=time.time() + 10):
            scan_agents(self.store, self.templates)
        self.assertFalse(self.process())

    def test_automatic_mode_files_clear_matches_and_reviews_unknowns(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        photo = self.add_photo(b"Maya", "IMG_8412.JPG")
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        self.add_photo(b"unknown", "unknown.jpg")
        self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"done": 1, "review": 1})
        primary, = (self.year_output / "Locations" / "Unknown").iterdir()
        link, = (self.year_output / "People" / "Maya").iterdir()
        self.assertEqual(primary.name, photo.name)
        self.assertEqual(link.name, photo.name)
        self.assertTrue(link.samefile(primary))

    def test_same_named_photos_keep_both_copies(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        self.add_photo(b"Maya", "IMG_8412.JPG")
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        primary = self.year_output / "Locations" / "Unknown" / "IMG_8412.JPG"
        first = primary.read_bytes()

        (self.source / "second").mkdir()
        self.add_photo(b"group", "second/IMG_8412.JPG")
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        self.assertEqual(primary.read_bytes(), first)
        second, = (path for path in primary.parent.iterdir() if path != primary)
        self.assertEqual(keywords(second), ["Jordan", "Maya"])
        for person in ("Jordan", "Maya"):
            self.assertTrue((self.year_output / "People" / person / second.name).samefile(second))

    def test_changed_photo_cannot_be_exported_using_an_old_decision(self):
        photo = self.add_photo(b"Maya")
        self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        self.store.transition(job["id"], "review", "queued", job["result"] | {"tags": ["Maya"]})
        photo.write_bytes(b"changed")
        self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"skipped": 1})
        self.assertFalse(self.output.exists())

    def test_rematching_from_review_still_requires_review_in_automatic_mode(self):
        self.add_photo(b"Maya")
        self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        self.store.transition(job["id"], "review", "queued", {"review_again": True})
        self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"review": 1})
        self.assertFalse(self.output.exists())

    def test_retry_completes_partial_export_without_duplicate_copies(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        self.add_photo(b"group")
        self.assertTrue(self.process())

        def fail_last_link(primary, target):
            if target.parent.name == "Maya":
                raise OSError("Output temporarily unavailable")
            link_output(primary, target)

        with patch("photo_agent.link_output", side_effect=fail_last_link):
            self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"queued": 1})
        with patch("agent_store.time.time", return_value=time.time() + 10):
            self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"done": 1})
        for name in ("Maya", "Jordan"):
            copy, = (self.year_output / "People" / name).iterdir()
            self.assertEqual(keywords(copy), ["Jordan", "Maya"])
        maya, = (self.year_output / "People" / "Maya").iterdir()
        jordan, = (self.year_output / "People" / "Jordan").iterdir()
        self.assertTrue(maya.samefile(jordan))

    def test_incomplete_legacy_export_finishes_in_its_existing_folders(self):
        photo = self.add_photo(b"group")
        self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        result = job["result"] | {"tags": ["Jordan", "Maya"]}
        result.pop("year")
        self.store.transition(job["id"], "review", "queued", result)
        primary = self.output / "Jordan" / f"{photo.stem}--{job['id']}.jpg"
        primary.parent.mkdir(parents=True)
        primary.write_bytes(embed_keywords(photo.read_bytes(), result["tags"]))

        self.assertTrue(self.process())
        maya, = (self.output / "Maya").glob("*.jpg")
        self.assertTrue(primary.samefile(maya))
        self.assertFalse((self.year_output / "People").exists())

    def test_match_requires_margin_between_different_people(self):
        references = [("Maya", [1, 0]), ("Maya", [0.99, 0]), ("Jordan", [0.95, 0])]
        self.assertIsNone(match_face([1, 0], references)["name"])
        self.assertEqual(match_face([1, 0], references[:2])["name"], "Maya")

    def test_settings_reject_overlapping_folders_and_unsafe_person_names(self):
        with self.assertRaises(ValueError):
            photo_settings(str(self.source), str(self.source / "sorted"))
        for name in ("..", "CON", "sub/folder", "trailing."):
            with self.subTest(name=name), self.assertRaises(ValueError):
                person_name(name)

    def test_untagged_photo_saved_from_review_is_only_exported_once(self):
        photo = self.add_photo(b"mountains", taken="0000:00:00 00:00:00", modified=datetime(2000, 1, 1, 12).timestamp())
        with patch.object(self.organizer.model, "faces", return_value=[]):
            self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        agent = self.store.get_agent(self.agent_id)
        decision = photo_decision(agent, job["result"], [])
        self.store.transition(job["id"], "review", "queued", decision)
        self.assertTrue(self.process())
        copy, = (self.output / "2000" / "Locations" / "Unknown").glob("*.jpg")
        self.assertEqual(copy.read_bytes(), photo.read_bytes())
        self.assertEqual(copy.stat().st_mtime_ns, photo.stat().st_mtime_ns)

        # OneDrive and other sync clients can change timestamps without editing the image.
        older = time.time() - 20
        os.utime(photo, (older, older))
        with patch("photo_agent.time.time", return_value=time.time() + 10):
            scan_agents(self.store, self.templates)
        with patch.object(self.organizer.model, "faces", side_effect=AssertionError("Redundant analysis")):
            self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"done": 1, "skipped": 1})

    def test_recycle_rechecks_copies_and_is_restart_safe(self):
        settings = self.settings | {"automatic": True, "recycle_originals": True}
        self.store.update_agent(self.agent_id, True, settings)
        photo = self.add_photo(b"Maya")
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        pending, = self.store.jobs(self.agent_id, ("queued",))
        output = Path(pending["result"]["outputs"][0])
        tagged = output.read_bytes()
        self.assertTrue(photo.exists())

        output.write_bytes(b"changed")
        with patch("photo_agent.recycle_source") as recycle:
            self.assertTrue(self.process())
            recycle.assert_not_called()
        self.assertTrue(photo.exists())

        output.write_bytes(tagged)
        with (patch("agent_store.time.time", return_value=time.time() + 10),
              patch("photo_agent.recycle_source", side_effect=lambda source: source.unlink()) as recycle):
            interrupted = self.store.claim([self.agent_id])
            self.assertEqual(self.organizer.process(self.store.get_agent(self.agent_id), interrupted)[0], "done")
            recycle.assert_called_once_with(photo)
        self.store.recover()
        with patch("photo_agent.recycle_source") as recycle:
            self.assertTrue(self.process())
            recycle.assert_not_called()
        self.assertFalse(photo.exists())
        self.assertEqual(self.store.counts(self.agent_id), {"done": 1})

    def test_previous_deletion_decision_keeps_original(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"recycle_originals": True})
        photo = self.add_photo(b"Maya")
        self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        result = {key: value for key, value in job["result"].items() if key != "year"}
        result.update(tags=["Maya"], categories=["Possible deletion"], recycle=False)
        self.store.transition(job["id"], "review", "queued", result)
        with patch("photo_agent.recycle_source") as recycle:
            self.assertTrue(self.process())
            recycle.assert_not_called()
        self.assertTrue(photo.exists())
        done, = self.store.jobs(self.agent_id, ("done",))
        self.assertEqual(len(done["result"]["outputs"]), 2)
        self.assertEqual(keywords(Path(done["result"]["outputs"][0])), ["Maya"])

    def test_subject_names_are_validated_as_folder_names(self):
        self.assertEqual(subject_categories("Location\n\nScenery"), ["Location", "Scenery"])
        for text in ("Scenery\nscenery", "Travel/Trips"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                subject_categories(text)

    def test_generated_tags_are_embedded_without_folder_labels(self):
        settings = self.settings | {
            "automatic": True, "vision_model": "local-vision",
        }
        self.store.update_agent(self.agent_id, True, settings)
        self.add_photo(b"landscape")
        response = {"descriptive_tags": ["Sunset", " beach ", "sunset", "Locations", "People"]}
        with (patch.object(self.organizer.model, "faces", return_value=[]),
              patch("photo_subjects.structured_chat", return_value=response) as chat):
            self.assertTrue(self.process())
        schema = chat.call_args.args[2]
        self.assertEqual(list(schema["properties"]), ["descriptive_tags"])
        self.assertTrue(self.process())

        copy, = (self.year_output / "Locations" / "Unknown").glob("*.jpg")
        self.assertEqual(keywords(copy), ["Sunset", "beach"])

    def test_generated_tags_alone_produce_a_tagged_copy(self):
        self.store.update_agent(self.agent_id, True, self.settings | {
            "automatic": True, "vision_model": "local-vision",
        })
        photo = self.add_photo(b"landscape")
        with (patch.object(self.organizer.model, "faces", return_value=[]),
              patch("photo_subjects.structured_chat", return_value={"descriptive_tags": ["Sunset"]})):
            self.assertTrue(self.process())
        self.assertTrue(self.process())
        copy, = (self.year_output / "Locations" / "Unknown").iterdir()
        self.assertEqual(keywords(copy), ["Sunset"])
        self.assertTrue(photo.exists())

    def test_enabling_visual_tags_applies_only_to_photos_discovered_later(self):
        settings = self.settings | {"automatic": True, "vision_model": "local-vision", "visual_tags_since": None}
        self.store.update_agent(self.agent_id, True, settings)
        now = time.time()
        with patch("time.time", return_value=now):
            older = self.add_photo(b"older", "older.jpg")
        self.store.update_agent(self.agent_id, True, settings | {"visual_tags_since": now + 15})
        with patch("time.time", return_value=now + 10):
            self.add_photo(b"newer", "newer.jpg")

        with (patch.object(self.organizer.model, "faces", return_value=[]),
              patch("photo_agent.suggest_visual_tags", return_value=["Sunset"]) as vision):
            for _ in range(4):
                self.assertTrue(self.process())
        self.assertEqual(vision.call_count, 1)
        jobs = {Path(job["item"]).name: job["result"] for job in self.store.jobs(self.agent_id, ("done",))}
        self.assertEqual(Path(jobs["older.jpg"]["outputs"][0]).read_bytes(), older.read_bytes())
        self.assertEqual(keywords(Path(jobs["newer.jpg"]["outputs"][0])), ["Sunset"])
        with patch("time.time", return_value=now + 30):
            self.store.enqueue(self.agent_id, [(str(older), "changed-version")])
        updated, = self.store.jobs(self.agent_id, ("queued",))
        self.assertLess(updated["discovered"], now + 15)

    def test_gps_city_is_embedded_without_a_vision_model(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        gps = gps_tags((39, 44, 21), "N", (104, 59, 6), "W")
        photo = self.add_photo(b"Colorado", gps=gps, taken="1999:12:31 23:59:59")
        with patch.object(self.organizer.model, "faces", return_value=[]):
            self.assertTrue(self.process())
        self.assertTrue(self.process())

        copy, = (self.output / "1999" / "Locations" / "Denver, Colorado").glob("*.jpg")
        self.assertEqual(keywords(copy), ["Denver", "Colorado"])
        self.assertEqual(photo_coordinates(copy.read_bytes()), photo_coordinates(photo.read_bytes()))
        completed, = self.store.jobs(self.agent_id, ("done",))
        self.assertEqual(completed["result"]["gps_city"], "Denver, Colorado")
        self.assertEqual(completed["result"]["outputs"], [str(copy)])

    def test_gps_location_uses_the_full_country_name_outside_the_united_states(self):
        gps = gps_tags((48, 51, 12), "N", (2, 20, 55), "E")
        self.assertEqual(city_from_photo(image_bytes(b"Paris", gps=gps)), "Paris, France")

    def test_gps_lacking_a_nearby_city_is_left_untagged(self):
        ocean = gps_tags((48, 52, 36), "S", (123, 23, 36), "W")
        data = image_bytes(b"Ocean", gps=ocean)
        latitude, longitude = photo_coordinates(data)
        self.assertAlmostEqual(latitude, -48.8767, places=4)
        self.assertAlmostEqual(longitude, -123.3933, places=4)
        self.assertIsNone(city_from_photo(data))
        self.assertIsNone(city_from_photo(image_bytes(b"No GPS")))

    def test_reviewed_gps_place_is_reused_by_another_agent_for_nearby_photos(self):
        original_gps = gps_tags((48, 52, 36), "S", (123, 23, 36), "W")
        nearby_gps = gps_tags((48, 52, 43), "S", (123, 23, 36), "W")
        distant_gps = gps_tags((48, 52, 45), "S", (123, 23, 36), "W")
        photo = self.add_photo(b"example", gps=original_gps)
        self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        self.assertIsNone(job["result"]["gps_city"])
        agent = self.store.get_agent(self.agent_id)
        decision = photo_decision(agent, job["result"], [], city="Ocean waypoint")
        self.assertTrue(self.organizer.gallery.save_review(job["id"], decision, {}, photo.read_bytes()))
        self.assertTrue(self.process())

        restarted = PhotoOrganizer(AgentStore(self.store.path))
        restarted.model = FakeFaces()
        other_source = self.root / "other-input"
        other_source.mkdir()
        settings = photo_settings(str(other_source), str(self.root / "other-output")) | {"automatic": True}
        other_agent = self.store.create_agent(PHOTO_KIND, "Other photos", settings)
        files = []
        for name, coordinates in (("nearby.jpg", nearby_gps), ("distant.jpg", distant_gps)):
            path = other_source / name
            path.write_bytes(image_bytes(b"Maya", gps=coordinates))
            files.append((str(path), version(path.stat())))
        self.store.enqueue(other_agent, files)
        for _ in range(3):
            self.assertTrue(process_next(self.store, {PHOTO_KIND: restarted}, [other_agent]))
        copies = {Path(job["item"]).stem: Path(job["result"]["outputs"][0])
                  for job in self.store.jobs(other_agent, ("done",))}
        self.assertEqual(copies["nearby"].parent.name, "Ocean waypoint")
        self.assertEqual(keywords(copies["nearby"]), ["Ocean waypoint", "Maya"])
        distant, = self.store.jobs(other_agent, ("review",))
        self.assertTrue(distant["result"]["location_prompt"])
        self.assertEqual(Path(distant["item"]).name, "distant.jpg")

    def test_first_unmatched_gps_photo_holds_nearby_photos_until_location_is_saved(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        first = self.add_photo(b"Maya", "first.jpg", gps=gps_tags((48, 52, 36), "S", (123, 23, 36), "W"))
        self.add_photo(b"Maya", "nearby.jpg", gps=gps_tags((48, 52, 43), "S", (123, 23, 36), "W"))
        no_gps = self.add_photo(b"Maya", "no-gps.jpg")
        for _ in range(4):
            self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"review": 1, "location_wait": 1, "done": 1})
        leader, = self.store.jobs(self.agent_id, ("review",))
        follower, = self.store.jobs(self.agent_id, ("location_wait",))
        self.assertEqual(Path(leader["item"]), first)
        self.assertTrue(leader["result"]["location_prompt"])
        self.assertEqual(follower["result"]["location_leader"], leader["id"])
        completed, = self.store.jobs(self.agent_id, ("done",))
        self.assertEqual(Path(completed["item"]), no_gps)
        self.assertEqual(Path(completed["result"]["outputs"][0]).parent.name, "Unknown")

        restarted = PhotoOrganizer(AgentStore(self.store.path))
        self.templates[PHOTO_KIND] = restarted
        agent = self.store.get_agent(self.agent_id)
        restarted.gallery.refresh_reviews(self.agent_id)
        self.assertEqual(self.store.counts(self.agent_id), {"review": 1, "location_wait": 1, "done": 1})
        decision = photo_decision(agent, leader["result"], ["Maya"], city="Ocean waypoint")
        self.assertTrue(restarted.gallery.save_review(leader["id"], decision, {}, first.read_bytes()))
        self.assertEqual(self.store.counts(self.agent_id), {"queued": 2, "done": 1})
        with patch("photo_agent.FaceModels", side_effect=AssertionError("Repeated face detection")):
            for _ in range(3):
                self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"done": 3})
        paths = list((self.year_output / "Locations" / "Ocean waypoint").glob("*.jpg"))
        self.assertEqual(len(paths), 2)
        self.assertTrue(all("Ocean waypoint" in keywords(path) for path in paths))

    def test_skipped_location_review_releases_nearby_photos(self):
        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        gps = gps_tags((48, 52, 36), "S", (123, 23, 36), "W")
        self.add_photo(b"Maya", "first.jpg", gps=gps)
        self.add_photo(b"Jordan", "next.jpg", gps=gps)
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        leader, = self.store.jobs(self.agent_id, ("review",))
        self.assertTrue(self.store.transition(leader["id"], "review", "skipped", {}))
        self.organizer.gallery.refresh_reviews(self.agent_id)
        self.assertTrue(self.process())
        updated, = self.store.jobs(self.agent_id, ("review",))
        self.assertEqual(Path(updated["item"]).name, "next.jpg")
        self.assertTrue(updated["result"]["location_prompt"])

    def test_reviewing_a_face_refreshes_the_other_agents_review_queue(self):
        example = self.add_photo(b"Maya older")
        source = self.root / "second-input"
        source.mkdir()
        pending = source / "later.jpg"
        pending.write_bytes(image_bytes(b"Maya later"))
        settings = photo_settings(str(source), str(self.root / "second-output")) | {"automatic": True}
        other_agent = self.store.create_agent(PHOTO_KIND, "More photos", settings)
        self.store.enqueue(other_agent, [(str(pending), version(pending.stat()))])
        self.assertTrue(self.process())
        self.assertTrue(process_next(self.store, self.templates, [other_agent]))
        self.assertEqual(self.store.counts(other_agent), {"review": 1})

        job, = self.store.jobs(self.agent_id, ("review",))
        decision = photo_decision(self.store.get_agent(self.agent_id), job["result"], ["Maya", "Taylor"])
        self.assertTrue(self.organizer.gallery.save_review(job["id"], decision, {1: "Maya"}, example.read_bytes()))
        self.assertEqual(self.store.counts(other_agent), {"queued": 1})
        self.assertEqual(PhotoOrganizer(self.store).gallery.people(), {"Jordan": 1, "Maya": 2, "Taylor": 0})
        self.assertTrue(process_next(self.store, self.templates, [other_agent]))
        self.assertTrue(process_next(self.store, self.templates, [other_agent]))
        self.assertEqual(self.store.counts(other_agent), {"done": 1})

    def test_legacy_galleries_merge_and_survive_agent_deletion(self):
        legacy = AgentStore(self.root / "legacy.sqlite3")
        first = legacy.create_agent(PHOTO_KIND, "First", self.settings)
        second = legacy.create_agent(PHOTO_KIND, "Second", self.settings)
        with legacy.connect() as db:
            db.executescript("""
                CREATE TABLE photo_people (agent_id TEXT, name_key TEXT, name TEXT);
                CREATE TABLE photo_references (agent_id TEXT, name_key TEXT, name TEXT, digest TEXT, embedding TEXT);
                CREATE TABLE photo_gallery_state (agent_id TEXT, revision INTEGER);
                CREATE TABLE photo_places (agent_id TEXT, latitude REAL, longitude REAL, name TEXT);
            """)
            db.execute("INSERT INTO photo_people VALUES (?, 'taylor', 'Taylor')", (first,))
            db.executemany("INSERT INTO photo_references VALUES (?, ?, ?, ?, ?)", [
                (first, "maya", "Maya", "maya-sample", "[1, 0]"),
                (second, "maya", "MAYA", "maya-sample", "[1, 0]"),
                (second, "jordan", "Jordan", "jordan-sample", "[0, 1]"),
            ])
            db.execute("INSERT INTO photo_gallery_state VALUES (?, 8)", (first,))
            db.execute("INSERT INTO photo_places VALUES (?, -48.876666666666665, -123.39333333333333, 'Ocean waypoint')", (first,))

        self.assertTrue(legacy.delete_agent(first))
        gallery = PhotoOrganizer(legacy).gallery
        self.assertEqual(gallery.people(), {"Jordan": 1, "Maya": 1, "Taylor": 0})
        self.assertEqual(gallery.reference_snapshot(), (9, [("Jordan", [0, 1]), ("Maya", [1, 0])]))
        gps = gps_tags((48, 52, 36), "S", (123, 23, 36), "W")
        self.assertEqual(gallery.location_from_photo(image_bytes(b"Waypoint", gps=gps)), "Ocean waypoint")

    def test_labeled_faces_build_references_for_different_appearances(self):
        example = self.add_photo(b"Maya older", "older.jpg")
        self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        self.assertIsNone(job["result"]["faces"][0]["name"])
        agent = self.store.get_agent(self.agent_id)
        decision = photo_decision(agent, job["result"], ["Maya"], [])
        self.assertTrue(self.organizer.gallery.save_review(
            job["id"], decision, {1: "Maya"}, example.read_bytes(),
        ))
        self.assertTrue(self.process())

        self.store.update_agent(self.agent_id, True, self.settings | {"automatic": True})
        self.add_photo(b"Maya later", "later.jpg")
        self.add_photo(b"Maya", "younger.jpg")
        for _ in range(4):
            self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"done": 3})
        self.assertEqual(len(list((self.year_output / "People" / "Maya").glob("*.jpg"))), 3)
        self.assertEqual(self.organizer.gallery.people(), {"Jordan": 1, "Maya": 2})

    def test_saving_a_face_rechecks_the_pending_queue_without_rerunning_vision(self):
        settings = self.settings | {"automatic": True, "vision_model": "vision"}
        self.store.update_agent(self.agent_id, True, settings)
        example = self.add_photo(b"Maya older", "older.jpg")
        similar = self.add_photo(b"Maya later", "later.jpg")
        unresolved = self.add_photo(b"Unresolved", "unresolved.jpg")
        with patch("photo_agent.suggest_visual_tags", return_value=["portrait"]):
            for _ in range(3):
                self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"review": 3})
        job = next(job for job in self.store.jobs(self.agent_id, ("review",)) if Path(job["item"]) == example)
        decision = photo_decision(self.store.get_agent(self.agent_id), job["result"], ["Maya"], ["portrait"])
        self.assertTrue(self.organizer.gallery.save_review(
            job["id"], decision, {1: "Maya"}, example.read_bytes(),
        ))
        self.assertEqual(self.store.counts(self.agent_id), {"queued": 3})

        with (patch.object(self.organizer.model, "faces", side_effect=AssertionError("Redundant face detection")),
              patch("photo_agent.suggest_visual_tags", side_effect=AssertionError("Redundant vision call"))):
            for _ in range(4):
                self.assertTrue(self.process())
        self.assertEqual(self.store.counts(self.agent_id), {"done": 2, "review": 1})
        pending, = self.store.jobs(self.agent_id, ("review",))
        self.assertEqual(Path(pending["item"]), unresolved)
        promoted = next(job for job in self.store.jobs(self.agent_id, ("done",)) if Path(job["item"]) == similar)
        self.assertEqual(promoted["result"]["descriptive_tags"], ["portrait"])
        self.assertEqual(promoted["result"]["tags"], ["Maya"])

    def test_location_owns_copy_people_link_and_generic_keywords_are_omitted(self):
        settings = self.settings | {"vision_model": "vision", "recycle_originals": True}
        self.store.update_agent(self.agent_id, True, settings)
        photo = self.add_photo(b"Maya", existing_tags=["People", "Locations", "Existing"])
        self.assertTrue(self.process())
        job, = self.store.jobs(self.agent_id, ("review",))
        decision = photo_decision(
            self.store.get_agent(self.agent_id), job["result"], ["Maya"], ["Sunset"],
            city="Las Cruces, New Mexico",
        )
        self.store.transition(job["id"], "review", "queued", decision)
        self.assertTrue(self.process())

        pending, = self.store.jobs(self.agent_id, ("queued",))
        primary, person_link = map(Path, pending["result"]["outputs"])
        self.assertEqual(primary.parent, self.year_output / "Locations" / "Las Cruces, New Mexico")
        self.assertEqual(person_link.parent, self.year_output / "People" / "Maya")
        self.assertEqual({entry.name for entry in self.year_output.iterdir()}, {"Locations", "People", "Videos"})
        self.assertTrue(primary.samefile(person_link))
        self.assertFalse(primary.samefile(photo))
        with patch("photo_agent.recycle_source", side_effect=lambda source: source.unlink()):
            self.assertTrue(self.process())
        self.assertFalse(photo.exists())
        self.assertEqual(keywords(person_link), ["Existing", "Las Cruces", "New Mexico", "Maya", "Sunset"])

    def test_embedding_keeps_pixels_and_existing_metadata(self):
        for format in ("JPEG", "TIFF", "PNG", "WEBP"):
            with self.subTest(format=format):
                source = embed_keywords(image_bytes(b"Caption", format), ["Existing"])
                tagged = embed_keywords(source, ["Existing", "Jos\u00e9", "Scenery"])
                with ImageData(tagged) as metadata:
                    self.assertEqual(metadata.read_xmp()["Xmp.dc.subject"], ["Existing", "Jos\u00e9", "Scenery"])
                    self.assertEqual(metadata.read_exif()["Exif.Image.ImageDescription"], "Caption")
                with Image.open(BytesIO(source)) as original, Image.open(BytesIO(tagged)) as copy:
                    self.assertEqual(original.tobytes(), copy.tobytes())

    def test_bmp_uses_sidecar_and_verifies_it_before_recycling(self):
        settings = self.settings | {
            "automatic": True, "recycle_originals": True,
            "vision_model": "local-vision",
        }
        self.store.update_agent(self.agent_id, True, settings)
        photo = self.add_photo(b"landscape", "landscape.bmp")
        with (patch.object(self.organizer.model, "faces", return_value=[]),
              patch("photo_agent.suggest_visual_tags", return_value=["mountains"])):
            self.assertTrue(self.process())
        self.assertTrue(self.process())
        copy, = (self.year_output / "Locations" / "Unknown").glob("*.bmp")
        self.assertEqual(copy.read_bytes(), photo.read_bytes())
        sidecar = copy.with_suffix(".xmp")
        self.assertIn("mountains", sidecar.read_text())
        sidecar.write_text("changed")
        with patch("photo_agent.recycle_source") as recycle:
            self.assertTrue(self.process())
            recycle.assert_not_called()
        self.assertTrue(photo.exists())
