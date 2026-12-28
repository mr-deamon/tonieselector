import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_session
from app.models import Album, Series, Track
from app.services.scanner import process_inbox

with patch.object(settings, "data_root", Path(__file__).resolve().parents[1] / "data"):
    from app.main import app


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)

    def test_untagged_flat_audio_is_imported_under_filename(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "Unlabeled story.mp3").touch()
        (inbox / "Unlabeled story.jpg").touch()
        with (
            Session(self.engine) as session,
            patch("app.services.scanner.settings.data_root", self.root),
            patch("app.services.scanner._read_album_name_from_metadata", return_value=None),
            patch("app.services.scanner._read_duration_seconds", return_value=30),
            patch("app.services.scanner._extract_embedded_artwork", return_value=None),
        ):
            result = process_inbox(session)
            album = session.scalar(select(Album))
            self.assertEqual((result["staged"], result["added"]), (2, 1))
            self.assertEqual(album.name, "Unlabeled story")
            self.assertEqual([track.path for track in album.tracks],
                             [str(self.root / "library" / "Unlabeled story" / "Unlabeled story" / "Unlabeled story.mp3")])
            self.assertTrue((Path(album.path) / "Unlabeled story.jpg").exists())

    def test_failed_import_moves_audio_to_rejected(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "Broken story.mp3").touch()
        with (
            Session(self.engine) as session,
            patch("app.services.scanner.settings.data_root", self.root),
            patch("app.services.scanner._read_album_name_from_metadata", return_value=None),
            patch("app.services.scanner._upsert_album", side_effect=RuntimeError("bad metadata")),
            self.assertLogs("app.services.scanner", level="ERROR"),
        ):
            result = process_inbox(session)
            self.assertEqual(result["rejected"], 1)
            self.assertIsNone(session.scalar(select(Album)))
            self.assertFalse((self.root / "library" / "Broken story" / "Broken story").exists())
            self.assertTrue((self.root / "rejected" / "Broken story" / "Broken story" / "Broken story.mp3").exists())

    def test_upload_uses_submitted_album_order_and_rejects_missing_ids(self):
        with Session(self.engine) as session:
            series = Series(name="Stories", slug="stories")
            for index in (1, 2):
                album = Album(series=series, name=f"Story {index}", slug=f"story-{index}",
                              path=str(self.root / f"story-{index}"), duration_seconds=60)
                album.tracks.append(Track(title=f"Track {index}", path=str(self.root / f"{index}.mp3"),
                                          duration_seconds=60, track_no=1))
            session.add(series)
            session.commit()
            ids = [album.id for album in series.albums]

            app.dependency_overrides[get_session] = lambda: session
            self.addCleanup(app.dependency_overrides.clear)

            async def render_message(request, db, message, message_type):
                return JSONResponse({"message": message, "type": message_type})

            client = TestClient(app)
            with (
                patch("app.main._render_with_message", side_effect=render_message),
                patch("app.main.MyToniesClient.upload_album_files", new_callable=AsyncMock) as upload,
            ):
                response = client.post("/upload-to-tonie", content=urlencode([
                    ("selected_album_ids", str(ids[1])),
                    ("selected_album_ids", str(ids[0])),
                    ("figure_id", "figure"),
                ]), headers={"content-type": "application/x-www-form-urlencoded"})
                self.assertEqual(response.json()["type"], "success")
                self.assertEqual(upload.await_args.args[1], [self.root / "2.mp3", self.root / "1.mp3"])

                response = client.post("/upload-to-tonie", content=urlencode([
                    ("selected_album_ids", str(ids[0])),
                    ("selected_album_ids", "9999"),
                    ("figure_id", "figure"),
                ]), headers={"content-type": "application/x-www-form-urlencoded"})
                self.assertEqual(response.json()["type"], "error")
                self.assertEqual(upload.await_count, 1)

    def test_analytics_container_switch_controls_both_pages(self):
        with (
            Session(self.engine) as session,
            patch("app.main.MyToniesClient.list_figures", new_callable=AsyncMock, return_value=[]),
        ):
            app.dependency_overrides[get_session] = lambda: session
            self.addCleanup(app.dependency_overrides.clear)
            client = TestClient(app)
            for enabled in (True, False):
                with patch.object(settings, "analytics_enabled", enabled):
                    for path in ("/", "/manage"):
                        with self.subTest(enabled=enabled, path=path):
                            html = client.get(path).text
                            self.assertEqual("https://gc.zgo.at/count.js" in html, enabled)
                            self.assertEqual("id=\"analytics-opt-in\"" in html, enabled)


if __name__ == "__main__":
    unittest.main()
