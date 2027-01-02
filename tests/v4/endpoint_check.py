"""Sign-in and every renewal stay on the local connector, whatever addresses it gives. Loopback and fake passwords only."""

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Thread
import unittest
from unittest.mock import patch

from connector_check import Case as ConnectorCase
from fake_connector import PASSWORD, PUBLIC
from jarvis.v4 import link
from jarvis.v4.connector import ConnectorError

ENDPOINTS = ("registration_endpoint", "authorization_endpoint", "token_endpoint")
DISCOVERY = [("GET", "/.well-known/oauth-protected-resource/mcp"), ("GET", "/.well-known/oauth-authorization-server")]
MISSING = object()


class Case(ConnectorCase):
    """The fake connector, and a second local server that stands for any other place. Nothing may reach it."""

    def setUp(self):
        super().setUp()
        self.elsewhere = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def _seen(self):
                test.elsewhere.append((self.command, self.path))
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = _seen

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.other = f"127.0.0.1:{server.server_address[1]}"
        self.looked_up = []
        real = socket.getaddrinfo

        def local_only(host, *args, **more):
            name = host.decode() if isinstance(host, bytes) else host
            if name not in ("127.0.0.1", "localhost", "::1", None):
                self.looked_up.append(name)
                raise socket.gaierror(f"this test asks no name server: {name}")
            return real(host, *args, **more)

        patcher = patch.object(socket, "getaddrinfo", local_only)
        patcher.start()
        self.addCleanup(patcher.stop)

    def strange(self):
        """Paths that are not one rooted path on the connector, as they are advertised or saved."""
        return [f"@{self.other}/token", f"user:x@{self.other}/token", ".example.invalid/token", "0/token", ":1/token",
                "token", "", f"//{self.other}/token", f"/..//{self.other}/token", f"/\\{self.other}/token", "/to\nken",
                "/token?next=1", "/token#part", None, 7, ["/token"], {"path": "/token"}, "/\ud800",
                "/to\x85ken", "/" + "\u00e9" * 30000]

    def nothing_left(self):
        self.assertEqual((self.elsewhere, self.looked_up), ([], []))


class Check(Case):
    def test_only_one_rooted_path_on_the_same_local_address_is_accepted(self):
        for base in ("http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787", "http://localhost", "http://localhost:80"):
            for path in ("/token", "/oauth/v2/token", "/t%20k", "/a:b@c/token"):
                with self.subTest(base=base, path=path):
                    found = link.local_endpoint(base, path)
                    home = link.httpx.URL(base)
                    self.assertEqual((found.scheme, found.host, found.port), (home.scheme, home.host, home.port))
                    self.assertEqual(found.userinfo, b"")
                    self.assertEqual(found.raw_path.decode(), path)
            for path in self.strange():
                with self.subTest(base=base, path=path), self.assertRaises(ValueError):
                    link.local_endpoint(base, path)

    def test_the_connector_itself_must_be_local(self):
        for base in ("http://connector.example.invalid", "http://192.0.2.1:8787", "https://127.0.0.1:8787",
                     "http://127.0.0.1.example.invalid", f"http://127.0.0.1@{self.other}", "http://user:x@127.0.0.1:8787",
                     "ftp://127.0.0.1", "", "127.0.0.1:8787", "http://[bad", "http://127.0.0.1:port"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                link.local_endpoint(base, "/token")


class SignIn(Case):
    def refused(self):
        self.fake.requests.clear()
        self.fake.clients, self.fake.password_tries = {}, 0
        with self.assertRaises(link.LinkError) as caught:
            link.sign_in(self.fake.url, PASSWORD, self.file)
        self.assertIn("couldn't use", str(caught.exception))
        self.assertNotIn(self.other, str(caught.exception))
        self.assertEqual(self.fake.requests, DISCOVERY)     # not even the registration
        self.assertEqual((self.fake.clients, self.fake.password_tries), ({}, 0))
        self.nothing_left()

    def test_the_public_address_is_only_a_name_and_its_path_is_used_here(self):
        link.sign_in(self.fake.url, PASSWORD, self.file)
        self.assertEqual(self.fake.requests, [*DISCOVERY, ("POST", "/register"), ("GET", "/authorize"),
                                              ("POST", "/approve"), ("POST", "/token")])
        self.assertEqual(link.read_link(self.file)["tokenPath"], "/token")
        self.nothing_left()

    def test_ordinary_spellings_of_the_same_addresses_work(self):
        for form in ("{path}", self.fake.url + "{path}", "HTTPS://CONNECTOR.example.invalid:443{path}", PUBLIC + "{path}?a=1"):
            self.fake.endpoints = {name: form.format(path=path) for name, path in
                                   zip(ENDPOINTS, ("/register", "/authorize", "/token"))}
            with self.subTest(form=form):
                self.file.unlink(missing_ok=True)
                link.sign_in(self.fake.url, PASSWORD, self.file)
                self.assertEqual(link.read_link(self.file)["tokenPath"], "/token")
        self.nothing_left()

    def advertised(self):
        # What is left after the public name is dropped has to be one rooted path. "?" and "#" parts go with the name.
        yield from (value for value in self.strange() if value not in ("/token?next=1", "/token#part", "/to\nken",
                                                                       f"//{self.other}/token"))
        yield from (PUBLIC, PUBLIC + f"//{self.other}/token", f"mailto:x@{self.other}/token", f"https:@{self.other}/token",
                    "https://[bad/token", MISSING)

    def test_any_other_address_ends_it_before_anything_is_sent(self):
        for name in ENDPOINTS:
            for value in self.advertised():
                with self.subTest(endpoint=name, value=value):
                    self.fake.endpoints = {name: value}
                    if value is MISSING:
                        self.fake.endpoints = {}
                        with self.without(name):
                            self.refused()
                    else:
                        self.refused()
                    self.assertFalse(self.file.exists())
                    self.assertFalse(self.file.parent.exists() and list(self.file.parent.iterdir()))

    @contextmanager
    def without(self, name):
        """Metadata that lacks one of the three."""
        real = json.dumps
        with patch("fake_connector.json.dumps", lambda body, *args, **more: real(
                {key: value for key, value in body.items() if key != name} if isinstance(body, dict) else body, *args, **more)):
            yield

    def test_an_earlier_sign_in_is_left_as_it_was(self):
        link.sign_in(self.fake.url, PASSWORD, self.file)
        before = self.file.read_bytes()
        for name in ENDPOINTS:
            self.fake.endpoints = {name: f"@{self.other}/token"}
            self.refused()
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual([path.name for path in self.file.parent.iterdir()], [self.file.name])

    def test_a_redirect_is_never_followed(self):
        for path in ("/register", "/authorize", "/approve", "/token", DISCOVERY[0][1], DISCOVERY[1][1]):
            self.fake.moved = {path: f"http://{self.other}{path}"}
            with self.subTest(path=path), self.assertRaises(link.LinkError):
                link.sign_in(self.fake.url, PASSWORD, self.file)
            self.assertFalse(self.file.exists())
        self.nothing_left()

    def test_a_redirect_that_makes_no_sense_is_a_plain_error_too(self):
        for path in ("/register", "/authorize", "/approve", "/token", DISCOVERY[0][1], DISCOVERY[1][1]):
            self.fake.moved = {path: "https:@x"}
            with self.subTest(path=path), self.assertRaises(link.LinkError) as caught:
                link.sign_in(self.fake.url, PASSWORD, self.file)
            self.assertIn("couldn't use", str(caught.exception))
            self.assertFalse(self.file.exists())
        self.nothing_left()


class Renewal(Case):
    def save(self, path, *, expired=True):
        data = {**link.read_link(self.file), "tokenPath": path}
        if expired:
            data["accessExpiresAt"] = 0
        link.write_link(self.file, data)
        self.fake.requests.clear()
        return self.file.read_bytes()

    async def fails(self, connector):
        with self.assertNoLogs("jarvis"), self.assertRaises(ConnectorError) as caught:
            await connector.call("screenshot", {}, timeout=5)
        error = caught.exception
        self.assertEqual((error.code, error.ran), ("not_linked", False))
        self.assertIn("jarvis v4 link", str(error))         # says what to do about it
        self.assertNotIn(self.other, str(error))
        self.assertTrue(error.__cause__ is None and error.__suppress_context__)
        self.nothing_left()

    async def test_a_sign_in_saved_earlier_still_renews(self):
        connector = self.sign_in()
        for _ in range(2):
            before = link.read_link(self.file)
            self.save("/token")
            await connector.call("screenshot", {})
            self.assertEqual(self.fake.requests, [("POST", "/token"), ("POST", "/mcp")])
            after = link.read_link(self.file)
            self.assertNotEqual(after["refreshToken"], before["refreshToken"])
            self.assertEqual({key: after[key] for key in ("url", "tokenPath", "clientId", "resource")},
                             {key: before[key] for key in ("url", "tokenPath", "clientId", "resource")})
        self.assertEqual(self.fake.refreshes, 2)
        self.nothing_left()

    async def test_a_saved_address_that_leaves_is_never_used(self):
        connector = self.sign_in()
        for path in self.strange():
            with self.subTest(path=path):
                before = self.save(path)
                await self.fails(connector)
                self.assertEqual(self.fake.requests, [])
                self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.fake.refreshes, 0)
        self.save("/token")                 # the pair was never spent, so the right path still renews it
        await connector.call("screenshot", {})
        self.assertEqual(self.fake.refreshes, 1)

    async def test_the_same_holds_when_the_connector_refuses_a_fresh_token(self):
        connector = self.sign_in()
        before = self.save(f"@{self.other}/token", expired=False)
        self.fake.refuse_next = 1
        await self.fails(connector)
        self.assertEqual(self.fake.requests, [("POST", "/mcp")])
        self.assertEqual((self.fake.refreshes, self.file.read_bytes()), (0, before))

    async def test_every_later_renewal_is_checked_again(self):
        connector = self.sign_in()
        self.save("/token")
        await connector.call("screenshot", {})
        before = self.save(f"@{self.other}/token")
        for _ in range(3):
            await self.fails(connector)
        self.assertEqual((self.fake.refreshes, self.file.read_bytes()), (1, before))
        await asyncio.to_thread(link.sign_in, self.fake.url, PASSWORD, self.file)      # what the message says works
        await connector.call("screenshot", {})
        self.nothing_left()

    async def test_a_redirected_renewal_is_not_followed(self):
        connector = self.sign_in()
        before = self.save("/token")
        for location in (f"http://{self.other}/token", "https:@x"):
            self.fake.moved = {"/token": location}
            with self.subTest(location=location), self.assertRaises(ConnectorError):
                await connector.call("screenshot", {}, timeout=5)
            self.assertEqual(self.file.read_bytes(), before)
        self.nothing_left()


if __name__ == "__main__":
    unittest.main()
