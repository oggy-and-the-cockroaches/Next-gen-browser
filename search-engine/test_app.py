import os
import tempfile
import unittest

# Force SQLite in a temp file for isolated testing
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["DB_ENGINE"] = "sqlite"
os.environ["SQLITE_PATH"] = _tmp_db.name

from app import app, db  # noqa: E402


class NextGenBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await db.init_pool()
        self.client = app.test_client()

    async def asyncTearDown(self):
        await db.close()

    @classmethod
    def tearDownClass(cls):
        if os.path.exists(_tmp_db.name):
            try:
                os.remove(_tmp_db.name)
            except OSError:
                pass

    async def test_health_and_guest_flow(self):
        resp = await self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        data = await resp.get_json()
        self.assertEqual(data["db_backend"], "sqlite")
        self.assertFalse(data["authenticated"])

        # Guest login
        resp = await self.client.post("/api/guest")
        self.assertEqual(resp.status_code, 200)

        resp = await self.client.get("/api/user")
        self.assertEqual(resp.status_code, 200)
        user = await resp.get_json()
        self.assertEqual(user["username"], "Guest Explorer")

    async def test_register_and_login(self):
        resp = await self.client.post(
            "/api/register",
            json={"phone": "+15550001", "username": "alice", "password": "secret123"},
        )
        self.assertEqual(resp.status_code, 201)

        # Duplicate phone rejected
        resp = await self.client.post(
            "/api/register",
            json={"phone": "+15550001", "username": "alice2", "password": "secret123"},
        )
        self.assertEqual(resp.status_code, 409)

        resp = await self.client.post(
            "/api/login",
            json={"phone": "+15550001", "password": "secret123"},
        )
        self.assertEqual(resp.status_code, 200)

    async def test_bookmarks_history_passwords_extensions_downloads(self):
        await self.client.post("/api/guest")

        # Bookmarks
        resp = await self.client.post(
            "/api/bookmarks",
            json={"title": "Example", "url": "https://example.com"},
        )
        self.assertEqual(resp.status_code, 201)
        resp = await self.client.get("/api/bookmarks")
        bookmarks = await resp.get_json()
        self.assertTrue(any(b["url"] == "https://example.com" for b in bookmarks))

        # Passwords (encrypted at rest)
        resp = await self.client.post(
            "/api/passwords",
            json={
                "site_url": "https://github.com",
                "site_name": "GitHub",
                "login_username": "dev",
                "password": "my-vault-password",
            },
        )
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.get("/api/passwords")
        pw_list = await resp.get_json()
        self.assertEqual(len(pw_list), 1)
        pw_id = pw_list[0]["id"]
        resp = await self.client.get(f"/api/passwords/{pw_id}")
        pw_val = await resp.get_json()
        self.assertEqual(pw_val["password"], "my-vault-password")

        # Autofill
        resp = await self.client.post(
            "/api/autofill",
            json={"form_data": [{"name": "email", "value": "dev@example.com", "type": "email"}]},
        )
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.get("/api/autofill?field_name=email")
        suggestions = await resp.get_json()
        self.assertEqual(suggestions[0]["value"], "dev@example.com")

        # Downloads
        resp = await self.client.post(
            "/api/downloads",
            json={"filename": "report.pdf", "file_path": "/tmp/report.pdf", "file_size": 1024},
        )
        self.assertEqual(resp.status_code, 200)
        resp = await self.client.get("/api/downloads")
        dls = await resp.get_json()
        self.assertEqual(dls[0]["filename"], "report.pdf")

        # Extensions + offline AI fallback
        resp = await self.client.post(
            "/api/extensions/generate",
            json={"prompt": "Enable dark mode"},
        )
        self.assertEqual(resp.status_code, 200)
        gen = await resp.get_json()
        self.assertIn("Dark Mode", gen["code"])

        resp = await self.client.post(
            "/api/extensions",
            json={"name": "Dark Mode", "description": "Dark theme", "code": gen["code"]},
        )
        self.assertEqual(resp.status_code, 201)

    async def test_search_fallback_and_view_ssrf_protection(self):
        await self.client.post("/api/guest")

        # Search fallback works even without Google CSE API keys
        resp = await self.client.get("/api/search?q=python")
        self.assertEqual(resp.status_code, 200)
        results = await resp.get_json()
        self.assertGreater(len(results), 0)

        # SSRF / localhost / file:// blocked on /view
        for bad_url in ("http://127.0.0.1:5000/", "http://localhost:8000", "file:///etc/passwd"):
            resp = await self.client.get(f"/view?url={bad_url}")
            self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
