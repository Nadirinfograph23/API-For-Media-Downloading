import os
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
