import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import rank
from media import FF, run
from youtube_upload import upload

LOCATION = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=test"


class Response:
    def __init__(self, status, headers=None, body=None):
        self.status_code = status
        self.ok = status < 400
        self.headers = headers or {}
        self.body = body or {}

    def json(self):
        return self.body


class YouTubeTests(unittest.TestCase):
    def test_resume_from_acknowledged_byte(self):
        class Service:
            ranges = []

            def put(self, url, **opts):
                self.ranges.append(opts["headers"]["Content-Range"])
                if len(self.ranges) == 1:
                    return Response(308, {"Range": "bytes=0-3"})
                self.tail = opts["data"]
                return Response(201, body={"id": "video-id123"})

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "clip.mp4"
            path.write_bytes(b"0123456789")
            service = Service()
            self.assertEqual(
                upload(path, {}, "token", LOCATION, self.fail, http=service),
                "video-id123",
            )
            self.assertEqual(service.ranges, ["bytes */10", "bytes 4-9/10"])
            self.assertEqual(service.tail, b"456789")

    def test_saves_session_before_bytes_and_checks_an_ambiguous_put(self):
        operations = []

        class Service:
            def post(self, url, **opts):
                operations.append("create")
                return Response(200, {"Location": LOCATION})

            def put(self, url, **opts):
                operations.append(opts["headers"]["Content-Range"])
                if opts["data"]:
                    return Response(503)
                return Response(201, body={"id": "video-id123"})

        with tempfile.TemporaryDirectory() as temp, patch("youtube_upload.time.sleep"):
            path = Path(temp) / "clip.mp4"
            path.write_bytes(b"012345")
            self.assertEqual(
                upload(path, {}, "token", None, operations.append, http=Service()),
                "video-id123",
            )
        self.assertEqual(operations, ["create", LOCATION, "bytes 0-5/6", "bytes */6"])

    def test_expired_session_does_not_start_a_new_upload(self):
        class Service:
            def put(self, url, **opts):
                return Response(404)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "clip.mp4"
            path.write_bytes(b"test")
            with self.assertRaisesRegex(ValueError, "session expired"):
                upload(path, {}, "token", LOCATION, self.fail, http=Service())


class SelectionTests(unittest.TestCase):
    def test_five_disjoint_clips_and_short_source_fallback(self):
        rows = [
            [
                second,
                second + 3,
                "We learned something unexpected because the first approach failed.",
            ]
            for second in range(0, 181, 5)
        ]
        clips = rank(rows, {}, target=30, source_duration=180, distinct=True)
        self.assertEqual(len(clips), 5)
        for before, after in zip(clips, clips[1:], strict=False):
            self.assertLessEqual(before["end"], after["start"] + 0.000001)
        self.assertEqual(
            len(rank(rows[:7], {}, target=30, source_duration=36, distinct=True)), 1
        )


class AutomationAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.env = patch.dict(
            os.environ,
            {
                "AFTERTONE_DATA": str(cls.root),
                "AFTERTONE_OWNER_PASSWORD": "integration-test-only",
                "AFTERTONE_SOURCE_HOSTS": "media.example.com",
                "PUBLIC_URL": "http://localhost",
            },
        )
        cls.env.start()
        cls.addClassCleanup(cls.env.stop)
        import app as studio

        cls.studio = studio
        cls.client = studio.app.test_client()
        encoded = base64.b64encode(b"aftertone:integration-test-only").decode()
        cls.headers = {
            "Authorization": f"Basic {encoded}",
            "Origin": "http://localhost",
        }
        with studio.db() as db:
            db.execute(
                "INSERT INTO channel_destinations VALUES('personal','fixture-channel','Test channel')"
            )

    def post(self, **options):
        return self.client.post(
            "/api/automation",
            headers=self.headers,
            data={
                "link": "https://media.example.com/fixture.mp4",
                "rights": "on",
                "channel_id": "fixture-channel",
                **options,
            },
        )

    def test_owner_and_source_requirements(self):
        self.assertEqual(self.client.get("/api/automation").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/automation",
                headers={"Authorization": self.headers["Authorization"]},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.post(link="https://youtube.com/watch?v=ABCDEFGHIJK").status_code, 400
        )
        self.assertEqual(self.post(rights="").status_code, 400)

    def test_private_oauth_identifies_the_destination(self):
        google = {
            "GOOGLE_CLIENT_ID": "fixture-client",
            "GOOGLE_CLIENT_SECRET": "test-secret",
        }
        with (
            patch.dict(os.environ, google),
            patch(
                "app.google_token",
                return_value={
                    "refresh_token": "fixture-refresh",
                    "access_token": "fixture-access",
                },
            ),
            patch(
                "app.requests.get",
                return_value=Response(
                    200,
                    body={
                        "items": [
                            {
                                "id": "fixture-channel",
                                "snippet": {"title": "Test channel"},
                            }
                        ]
                    },
                ),
            ) as request,
        ):
            response = self.client.get(
                "/youtube/connect?return=automation", headers=self.headers
            )
            self.assertIn("youtube.readonly", response.location)
            with self.client.session_transaction() as session:
                state = session["state"]
            callback = self.client.get(
                f"/youtube/callback?state={state}&code=fixture-code",
                headers=self.headers,
            )
            self.assertEqual(callback.location, "/?automation=1")
            self.assertEqual(request.call_args.kwargs["params"]["mine"], "true")
        studio = self.client.get("/api/studio", headers=self.headers).json
        self.assertEqual(studio["destination"]["title"], "Test channel")
        self.assertEqual(
            self.post(
                publish="on",
                title_prefix="Examples",
                audience="general",
                visibility="private",
                channel_id="wrong-channel",
            ).status_code,
            400,
        )

    def test_five_rendered_portraits_and_persisted_upload_retry(self):
        original = self.root / "fixture.mp4"
        run(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=8",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=300:sample_rate=8000",
                "-t",
                "155",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                original,
            ]
        )
        srt = "\n\n".join(
            f"{i + 1}\n00:{s // 60:02}:{s % 60:02},000 --> 00:{s // 60:02}:{s % 60:02},900\n"
            f"Because this is example number {i}, the team changed its original plan."
            for i, s in enumerate(range(0, 155, 2))
        )
        with self.studio.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO channels VALUES('personal','test-refresh')"
            )
        reply = self.post(
            srt=(io.BytesIO(srt.encode()), "fixture.srt"),
            publish="on",
            title_prefix="Examples",
            audience="general",
            visibility="private",
        )
        self.assertEqual(reply.status_code, 202, reply.json)
        job = reply.json["id"]
        self.assertEqual(self.post(request_id=job).status_code, 202)

        sessions = []
        uploaded_titles = []

        def first_pass(path, metadata, token, session_url, save_session):
            uploaded_titles.append(metadata["snippet"]["title"])
            self.assertEqual(
                metadata["status"],
                {"privacyStatus": "private", "selfDeclaredMadeForKids": False},
            )
            save_session(LOCATION)
            if len(uploaded_titles) == 2:
                raise ValueError(
                    "Simulated interruption after starting the second upload."
                )
            return "video-id001"

        def second_pass(path, metadata, token, session_url, save_session):
            sessions.append(session_url)
            uploaded_titles.append(metadata["snippet"]["title"])
            return f"video-id00{len(uploaded_titles) - 1}"

        def fake_fetch(url, path, **opts):
            self.assertEqual(opts["allowed_hosts"], {"media.example.com"})
            shutil.copyfile(original, path)
            return "Fixture"

        worker = self.studio.automation
        with (
            patch("automation.fetch", fake_fetch),
            patch.object(
                worker, "token", return_value={"access_token": "fixture-token"}
            ),
            patch("automation.upload", first_pass),
        ):
            self.assertTrue(worker.run_one())
        failed = worker.list("personal")[0]
        self.assertEqual(failed["status"], "Failed")
        self.assertEqual(len(failed["clips"]), 5)
        self.assertEqual(failed["clips"][0]["video"], "video-id001")
        self.assertFalse((worker.root / job / "source").exists())
        self.assertEqual(
            self.client.post(
                f"/api/automation/{job}/retry", headers=self.headers
            ).status_code,
            200,
        )
        with (
            patch.object(
                worker, "token", return_value={"access_token": "fixture-token"}
            ),
            patch("automation.upload", second_pass),
        ):
            self.assertTrue(worker.run_one())
        finished = worker.list("personal")[0]
        self.assertEqual(finished["status"], "Complete")
        self.assertEqual(sessions, [LOCATION, None, None, None])
        self.assertEqual(
            uploaded_titles,
            [
                "Examples 1",
                "Examples 2",
                "Examples 2",
                "Examples 3",
                "Examples 4",
                "Examples 5",
            ],
        )
        for position in range(1, 6):
            path = worker.clip_path("personal", job, position)
            info = subprocess.run(
                [FF, "-i", str(path)], capture_output=True, check=False
            )
            self.assertIn(b"540x960", info.stderr)
        self.assertIsNone(worker.clip_path("someone-else", job, 1))
        result = self.client.get(f"/api/automation/{job}/clips/1", headers=self.headers)
        self.assertEqual(result.mimetype, "video/mp4")
        result.close()
        response = self.client.get("/api/automation", headers=self.headers)
        self.assertNotIn("upload_id", json.dumps(response.json))

    def test_reconnected_account_stops_a_prepared_job(self):
        with self.studio.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO channels VALUES('personal','original-refresh')"
            )
        reply = self.post(
            publish="on", title_prefix="Bound", audience="general", visibility="private"
        )
        self.assertEqual(reply.status_code, 202, reply.json)
        job = reply.json["id"]
        with self.studio.db() as db:
            options = json.loads(
                db.execute(
                    "SELECT options FROM automations WHERE id=?", (job,)
                ).fetchone()[0]
            )
            options["link"] = ""
            db.execute(
                "UPDATE automations SET options=? WHERE id=?",
                (json.dumps(options), job),
            )
            db.execute(
                "INSERT INTO automation_clips VALUES(?,1,?,'fixture.mp4',NULL,NULL)",
                (
                    job,
                    json.dumps(
                        {
                            "title": "Bound",
                            "start": 0,
                            "end": 30,
                            "reasons": ["Fixture"],
                        }
                    ),
                ),
            )
            db.execute(
                "UPDATE channels SET refresh='different-account' WHERE owner='personal'"
            )
        with patch("automation.upload") as client:
            self.assertTrue(self.studio.automation.run_one())
            client.assert_not_called()
        self.assertIn(
            "channel connection changed",
            self.studio.automation.list("personal")[0]["detail"],
        )
