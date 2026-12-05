import os
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("API_SECRET", "unit-test-secret")
import main


class MediaApiSecurityTests(unittest.TestCase):
    def setUp(self):
        main.API_SECRET = "unit-test-secret"
        self.client = main.app.test_client()
        self.headers = {"x-api-secret": "unit-test-secret"}

    def test_health_is_minimal_and_public(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})

    def test_api_requires_header_secret(self):
        response = self.client.post(
            "/youtube/info",
            json={"url": "https://youtu.be/example"},
        )
        self.assertEqual(response.status_code, 401)

    def test_query_string_secret_is_not_accepted(self):
        response = self.client.get(
            "/youtube/cookie-status?secret=unit-test-secret"
        )
        self.assertEqual(response.status_code, 401)

    def test_off_platform_url_is_rejected_before_extraction(self):
        response = self.client.post(
            "/youtube/info",
            json={"url": "https://example.com/video"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["reason"], "invalid_url")

    def test_local_and_non_https_urls_are_rejected(self):
        self.assertFalse(main._valid_media_url("http://youtube.com/watch?v=x", "youtube"))
        self.assertFalse(main._valid_media_url("https://127.0.0.1/video", "youtube"))
        self.assertFalse(main._valid_media_url("https://localhost/video", "youtube"))

    def test_platform_hosts_are_scoped(self):
        self.assertTrue(main._valid_media_url("https://www.youtube.com/watch?v=x", "youtube"))
        self.assertTrue(main._valid_media_url("https://vm.tiktok.com/abc", "tiktok"))
        self.assertTrue(main._valid_media_url("https://pin.it/abc", "pinterest"))
        self.assertTrue(main._valid_media_url("https://fb.watch/abc", "facebook"))
        self.assertFalse(main._valid_media_url("https://youtube.com.attacker.test/x", "youtube"))

    def test_short_link_redirect_cannot_leave_platform(self):
        fake = Mock(status_code=302, headers={"Location": "https://example.com/steal"})
        with patch.object(main.req_lib, "head", return_value=fake):
            with self.assertRaises(ValueError):
                main._resolve_platform_short_url("https://pin.it/abc", "pinterest")

    def test_async_youtube_jobs_prepare_and_serve_video_and_audio(self):
        with tempfile.TemporaryDirectory() as job_root:
            with patch.object(main, "_YOUTUBE_JOB_ROOT", job_root):
                def fake_extract(url, extra=None, download=False):
                    output_template = extra["outtmpl"]
                    extension = "mp3" if any(
                        item.get("key") == "FFmpegExtractAudio"
                        for item in extra.get("postprocessors", [])
                    ) else "mp4"
                    output_path = os.path.join(os.path.dirname(output_template), f"Example.{extension}")
                    with open(output_path, "wb") as handle:
                        handle.write(b"prepared-media")
                    return {"title": "Example"}, "ios"

                with patch.object(main, "_extract_yt", side_effect=fake_extract):
                    for mode in ("video", "audio"):
                        with self.subTest(mode=mode):
                            created = self.client.post(
                                "/youtube/jobs",
                                json={"url": "https://youtu.be/example", "mode": mode},
                                headers=self.headers,
                            )
                            self.assertEqual(created.status_code, 202)
                            job_id = created.get_json()["job_id"]
                            status = None
                            for _ in range(50):
                                status = self.client.get(
                                    f"/youtube/jobs/{job_id}", headers=self.headers
                                )
                                if status.get_json().get("status") in ("ready", "failed"):
                                    break
                                time.sleep(0.02)
                            self.assertEqual(status.status_code, 200)
                            self.assertEqual(status.get_json()["status"], "ready")
                            file_response = self.client.get(
                                f"/youtube/jobs/{job_id}/file", headers=self.headers
                            )
                            self.assertEqual(file_response.status_code, 200)
                            self.assertEqual(file_response.data, b"prepared-media")
                            file_response.close()

    def test_async_youtube_job_failure_is_reported_and_partial_files_are_removed(self):
        with tempfile.TemporaryDirectory() as job_root:
            with patch.object(main, "_YOUTUBE_JOB_ROOT", job_root):
                with patch.object(main, "_extract_yt", side_effect=RuntimeError("simulated extractor failure")):
                    created = self.client.post(
                        "/youtube/jobs",
                        json={"url": "https://youtu.be/example", "mode": "video"},
                        headers=self.headers,
                    )
                    self.assertEqual(created.status_code, 202)
                    job_id = created.get_json()["job_id"]
                    status = None
                    for _ in range(50):
                        status = self.client.get(
                            f"/youtube/jobs/{job_id}", headers=self.headers
                        )
                        if status.get_json().get("status") == "failed":
                            break
                        time.sleep(0.02)
                    self.assertEqual(status.get_json()["status"], "failed")
                    self.assertIn("simulated extractor failure", status.get_json()["error"])
                    self.assertFalse(os.path.exists(os.path.join(job_root, job_id, "work")))
                    not_ready = self.client.get(
                        f"/youtube/jobs/{job_id}/file", headers=self.headers
                    )
                    self.assertEqual(not_ready.status_code, 409)

    def test_async_youtube_job_endpoints_require_header_secret(self):
        self.assertEqual(
            self.client.post(
                "/youtube/jobs",
                json={"url": "https://youtu.be/example", "mode": "video"},
            ).status_code,
            401,
        )
        self.assertEqual(self.client.get("/youtube/jobs/" + ("a" * 32)).status_code, 401)

    def test_async_youtube_job_rejects_invalid_mode(self):
        response = self.client.post(
            "/youtube/jobs",
            json={"url": "https://youtu.be/example", "mode": "document"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)

    def test_facebook_info_endpoint_uses_public_metadata(self):
        sample = {
            "id": "123",
            "title": "Public clip",
            "uploader": "Public page",
            "duration": 12,
            "thumbnail": "https://example.com/thumb.jpg",
            "formats": [],
        }
        with patch.object(main, "_facebook_extract", return_value=sample):
            response = self.client.post(
                "/facebook/info",
                json={"url": "https://www.facebook.com/watch/?v=123"},
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["title"], "Public clip")


if __name__ == "__main__":
    unittest.main()

# Latest branch validation includes redirect-boundary and Facebook endpoint coverage.
