"""Signed XPI of a version already on AMO (scripts/amo_signed_xpi.py)."""
import base64
import hashlib
import hmac
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location("amo_signed_xpi", ROOT / "scripts" / "amo_signed_xpi.py")
amo_signed_xpi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(amo_signed_xpi)

DETAIL = "https://addons.mozilla.org/api/v5/addons/addon/kitsune-zen@npv12.github.io/versions/v9.9.9/"
FILE = "https://addons.mozilla.org/firefox/downloads/file/1/kitsune-9.9.9.xpi"


def b64decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class FakeAmo:
    """Answers urlopen with canned bodies by URL, or raises HTTPError for an int."""

    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        body = self.responses[request.full_url]
        if isinstance(body, int):
            raise urllib.error.HTTPError(request.full_url, body, "error", {}, None)
        return io.BytesIO(body)


class AmoSignedXpiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        manifest = json.loads((ROOT / "extension" / "manifest.json").read_text())
        manifest["version"] = "9.9.9"
        (self.tmp / "manifest.json").write_text(json.dumps(manifest))
        self.out = self.tmp / "kitsune-9.9.9.xpi"

    def run_with(self, responses):
        amo = FakeAmo(responses)
        found = amo_signed_xpi.signed_xpi(self.tmp, self.out, "issuer", "secret", urlopen=amo)
        return found, amo

    def test_jwt_is_hs256_signed_by_the_secret(self):
        header, payload, signature = amo_signed_xpi.jwt("issuer", "secret", now=1000).split(".")
        expected = hmac.new(b"secret", f"{header}.{payload}".encode(), hashlib.sha256).digest()
        self.assertEqual(b64decode(signature), expected)
        self.assertEqual(json.loads(b64decode(header)), {"alg": "HS256", "typ": "JWT"})
        claims = json.loads(b64decode(payload))
        self.assertEqual((claims["iss"], claims["iat"], claims["exp"]), ("issuer", 1000, 1060))
        self.assertTrue(claims["jti"])

    def test_approved_version_downloads_the_signed_file_with_auth(self):
        detail = json.dumps({"file": {"status": "public", "url": FILE}}).encode()
        found, amo = self.run_with({DETAIL: detail, FILE: b"signed xpi"})
        self.assertTrue(found)
        self.assertEqual(self.out.read_bytes(), b"signed xpi")
        self.assertEqual([r.full_url for r in amo.requests], [DETAIL, FILE])
        self.assertTrue(all(r.get_header("Authorization").startswith("JWT ") for r in amo.requests))

    def test_version_not_on_amo_needs_signing(self):
        found, _ = self.run_with({DETAIL: 404})
        self.assertFalse(found)
        self.assertFalse(self.out.exists())

    def test_version_awaiting_review_fails(self):
        detail = json.dumps({"file": {"status": "unreviewed", "url": FILE}}).encode()
        with self.assertRaisesRegex(amo_signed_xpi.AmoError, "'unreviewed' on AMO"):
            self.run_with({DETAIL: detail})
        self.assertFalse(self.out.exists())

    def test_other_http_errors_fail(self):
        with self.assertRaisesRegex(amo_signed_xpi.AmoError, "HTTP 401"):
            self.run_with({DETAIL: 401})


if __name__ == "__main__":
    unittest.main()
