import unittest
import json
from unittest.mock import patch

from deploy.push_standby_accounts import LOCAL_BRIDGE, SOURCE, TARGET, projection, synchronize


class StandbyProjectionTests(unittest.TestCase):
    def test_only_complete_managed_access_tokens_are_copied(self):
        rows = [
            {"astrogate_managed_by": "astrogate-gateway", "astrogate_source_id": "42",
             "access_token": "managed-access", "refresh_token": "never-copy", "email": "test@example.com"},
            {"access_token": "independent-access", "refresh_token": "independent-refresh"},
        ]
        result = projection(rows, minimum=1)
        self.assertEqual(result, {"complete": True, "accounts": [
            {"source_id": "42", "access_token": "managed-access", "email": "test@example.com"}]})
        self.assertNotIn("refresh_token", str(result))
        with self.assertRaises(ValueError):
            projection(rows)

    def test_duplicate_source_cannot_replace_authorization(self):
        rows = [{"astrogate_managed_by": "astrogate-gateway", "astrogate_source_id": "42", "access_token": "one"},
                {"astrogate_managed_by": "astrogate-gateway", "astrogate_source_id": "42", "access_token": "two"}]
        with self.assertRaises(ValueError):
            projection(rows, minimum=1)

    def test_sync_updates_primary_status_then_standby_without_refresh_tokens(self):
        records = [{"astrogate_managed_by": "astrogate-gateway", "astrogate_source_id": str(i),
                    "access_token": "access-" + str(i), "refresh_token": "never-copy"} for i in range(50)]
        calls = []

        class Response:
            status = 200

            def __init__(self, content):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return None

            def read(self, *_):
                return self.content

        class Opener:
            def open(self, request, timeout):
                calls.append(request)
                if request.full_url == SOURCE + "/api/accounts":
                    return Response(json.dumps({"items": records}).encode())
                return Response(json.dumps({"last_success": 1, "synced": 50, "skipped": 0, "removed": 0}).encode())

        with patch.dict("os.environ", {"ASTROGATE_UPSTREAM_URL": SOURCE,
                                      "ASTROGATE_UPSTREAM_API_KEY": "a" * 32,
                                      "ASTROGATE_GATEWAY_BRIDGE_KEY": "b" * 32}), \
             patch("urllib.request.build_opener", return_value=Opener()):
            synchronize()
        self.assertEqual([call.full_url for call in calls], [SOURCE + "/api/accounts", LOCAL_BRIDGE, TARGET])
        self.assertNotIn("never-copy", calls[2].data.decode())


if __name__ == "__main__":
    unittest.main()
