"""Exercise the read API against a scripted loopback-only HTTP fixture."""

import os
import sys
import threading
import traceback
import unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
import qbittorrent_client as qbt

LOGIN = "/api/v2/auth/login"
LOGOUT = "/api/v2/auth/logout"
VERSION = "/api/v2/app/version"
WEBAPI = "/api/v2/app/webapiVersion"
INFO = "/api/v2/torrents/info"
FILES = "/api/v2/torrents/files?hash="
TID = "a1" * 20
SID = "QBT_SID_43210=synthetic+session/token"
COOKIE = SID + "; Path=/; HttpOnly; SameSite=Lax; expires=Wed, 01 Jan 2098 00:00:00 GMT"
USER = "sample +&=%雪"
PASSWORD = "synthetic +&=%🔑"


class ScriptedHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def dispatch(self):
        request_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.command, self.path, self.headers, request_body))
        if not self.server.replies:
            self.send_error(500)
            return
        status, body, headers = self.server.replies.popleft()
        if status is None:
            self.server.stall.wait(3)
            return
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if not any(name in ("Content-Length", "Transfer-Encoding", "Connection") for name, _ in headers):
            self.send_header("Content-Length", str(len(body)))
        if status == 204 and body:
            # Send the invalid payload with the headers so the client can see
            # it without waiting for extra data on a bodyless response.
            self._headers_buffer.extend([b"\r\n", body])
            self.flush_headers()
            return
        self.end_headers()
        if body:
            self.wfile.write(body)

    do_GET = do_POST = dispatch


class QBittorrentClientTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), ScriptedHandler)
        self.server.requests = []
        self.server.replies = deque()
        self.server.stall = threading.Event()
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.client = self.make_client()

    def stop_server(self):
        self.server.stall.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def make_client(self, **kwargs):
        return qbt.QBittorrentClient(port=self.server.server_port, **kwargs)

    def reply(self, status=200, body=b"", *headers):
        self.server.replies.append((status, body, headers))

    def login_reply(self, *, cookie=COOKIE, app=b"v5.3.2", webapi=b"2.16.2"):
        self.reply(204, b"", ("Set-Cookie", cookie))
        self.reply(body=app)
        self.reply(body=webapi)

    def login(self):
        self.login_reply()
        self.client.login(USER, PASSWORD)

    def test_login_form_cookie_versions_and_same_origin_headers(self):
        self.login_reply()
        self.reply(body=b"[]")
        # The client must ignore proxy variables, including an empty no_proxy.
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}):
            self.client.login(USER, PASSWORD)
            self.assertEqual(self.client.torrents_info(), [])
        self.assertEqual(self.client.app_version(), "v5.3.2")
        self.assertEqual(self.client.webapi_version(), "2.16.2")
        requests = self.server.requests
        self.assertEqual([(method, path) for method, path, _, _ in requests],
                         [("POST", LOGIN), ("GET", VERSION), ("GET", WEBAPI), ("GET", INFO)])
        authority = f"127.0.0.1:{self.server.server_port}"
        for _, _, headers, _ in requests:
            self.assertEqual(headers.get_all("Host"), [authority])
            self.assertEqual(headers["Origin"], "http://" + authority)
            self.assertEqual(headers["Referer"], "http://" + authority + "/")
            self.assertNotIn("Authorization", headers)
        self.assertNotIn("Cookie", requests[0][2])
        self.assertEqual(requests[0][2]["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(parse_qs(requests[0][3].decode("ascii"), strict_parsing=True),
                         {"username": [USER], "password": [PASSWORD]})
        for _, _, headers, _ in requests[1:]:
            self.assertEqual(headers.get_all("Cookie"), [SID])

    def test_constructor_rejects_non_loopback_options_and_bad_values(self):
        for port in (True, 8080.0, "8080", 0, -1, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                qbt.QBittorrentClient(port=port)
        for timeout in (True, "1", 0, -1, 61, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.make_client(timeout=timeout)
        for key in ("host", "url", "proxy"):
            with self.subTest(key=key), self.assertRaises(TypeError):
                self.make_client(**{key: "https://example.invalid"})
        self.assertEqual(self.server.requests, [])

    def test_unverified_operations_are_local(self):
        for call in (self.client.torrents_info, self.client.app_version, self.client.webapi_version,
                     lambda: self.client.torrent_files(TID)):
            with self.assertRaises(qbt.QBittorrentNotLoggedInError):
                call()
        self.client.close()
        self.assertEqual(self.server.requests, [])

    def test_unknown_version_pair_rejected_and_cleanup_preserves_error(self):
        for app, webapi in ((b"v5.3.3", b"2.16.2"), (b"v5.3.2", b"2.16.1")):
            with self.subTest(app=app, webapi=webapi):
                self.login_reply(app=app, webapi=webapi)
                self.reply(500)
                with self.assertRaises(qbt.QBittorrentUnsupportedVersionError):
                    self.client.login(USER, PASSWORD)
                with self.assertRaises(qbt.QBittorrentNotLoggedInError):
                    self.client.torrents_info()
                self.assertEqual([request[1] for request in self.server.requests[-4:]],
                                 [LOGIN, VERSION, WEBAPI, LOGOUT])

    def test_401_and_403_on_login(self):
        for status, error in ((401, qbt.QBittorrentAuthenticationError), (403, qbt.QBittorrentPermissionError)):
            with self.subTest(status=status):
                self.reply(status)
                with self.assertRaises(error) as failure:
                    self.client.login(USER, PASSWORD)
                self.assertEqual(failure.exception.status, status)
        self.assertEqual([request[1] for request in self.server.requests], [LOGIN, LOGIN])

    def test_403_during_version_check_does_not_publish_session(self):
        self.reply(204, b"", ("Set-Cookie", COOKIE))
        self.reply(403)
        with self.assertRaises(qbt.QBittorrentPermissionError):
            self.client.login(USER, PASSWORD)
        with self.assertRaises(qbt.QBittorrentNotLoggedInError):
            self.client.torrents_info()
        self.assertEqual([request[1] for request in self.server.requests], [LOGIN, VERSION])

    def test_401_and_403_invalidate_existing_session_without_retry(self):
        for status, error in ((401, qbt.QBittorrentAuthenticationError), (403, qbt.QBittorrentPermissionError)):
            with self.subTest(status=status):
                self.login()
                self.reply(status)
                with self.assertRaises(error):
                    self.client.torrents_info()
                with self.assertRaises(qbt.QBittorrentNotLoggedInError):
                    self.client.torrents_info()
                self.assertEqual([request[1] for request in self.server.requests[-4:]],
                                 [LOGIN, VERSION, WEBAPI, INFO])

    def test_missing_malformed_and_ambiguous_cookies(self):
        before = len(self.server.requests)
        variants = (
            (), ("ignored=value; Path=/",), ("SID=obsolete; Path=/",),
            ("QBT_SID_43210=; Path=/",), ("QBT_SID_x=value; Path=/",),
            ("QBT_SID_65536=value; Path=/",), ("QBT_SID_43210=space value; Path=/",),
            (SID + "; Path=/private",), (SID + "; Path=/; Domain=example.invalid",),
            (SID + "; Path=/; Secure",), (SID + "; Path=/; Max-Age=0",),
            (SID + "; Path=/; Expires=Wed, 01 Jan 1997 00:00:00 GMT",),
            (SID + "; Path=/; Expires=invalid",), (COOKIE, COOKIE),
            (COOKIE, "QBT_SID_8080=another; Path=/"),
        )
        for cookies in variants:
            with self.subTest(cookies=cookies):
                self.reply(204, b"", *(("Set-Cookie", cookie) for cookie in cookies))
                with self.assertRaises(qbt.QBittorrentProtocolError):
                    self.client.login(USER, PASSWORD)
        self.assertEqual([request[1] for request in self.server.requests[before:]], [LOGIN] * len(variants))

    def test_login_requires_204_and_empty_response(self):
        self.reply(200, b"Ok.", ("Set-Cookie", COOKIE))
        with self.assertRaises(qbt.QBittorrentHTTPError):
            self.client.login(USER, PASSWORD)
        for body, framing in ((b"unexpected", ("Content-Length", "10")),
                              (b"unexpected", ("Content-Length", "0")),
                              (b"", ("Transfer-Encoding", "chunked"))):
            with self.subTest(framing=framing):
                self.reply(204, body, framing, ("Set-Cookie", COOKIE))
                with self.assertRaises(qbt.QBittorrentProtocolError):
                    self.client.login(USER, PASSWORD)

    def test_task_and_file_lists_with_include_files(self):
        self.login()
        self.reply(body=b'[{"name":"example"}]')
        self.reply(body=b"[]")
        self.reply(body=b'[{"has_metadata":true,"files":[{"name":"example.bin"}]}]')
        self.reply(body=b'[{"name":"example.bin"}]')
        self.assertEqual(self.client.torrents_info(), [{"name": "example"}])
        self.assertEqual(self.client.torrents_info(), [])
        self.assertEqual(self.client.torrents_info(include_files=True),
                         [{"has_metadata": True, "files": [{"name": "example.bin"}]}])
        self.assertEqual(self.client.torrent_files(TID.upper()), [{"name": "example.bin"}])
        self.assertEqual([path for _, path, _, _ in self.server.requests[-4:]],
                         [INFO, INFO, INFO + "?includeFiles=true", FILES + TID])

    def test_no_metadata_and_torrent_not_found_are_distinct(self):
        self.login()
        self.reply(body=b'[{"has_metadata":false}]')
        self.reply(body=b"[]")
        self.reply(404, b"unknown torrent")
        self.reply(404)
        self.assertEqual(self.client.torrents_info(include_files=True), [{"has_metadata": False}])
        self.assertEqual(self.client.torrent_files(TID), [])
        with self.assertRaises(qbt.QBittorrentTorrentNotFoundError) as failure:
            self.client.torrent_files(TID)
        self.assertEqual(failure.exception.status, 404)
        with self.assertRaises(qbt.QBittorrentHTTPError) as failure:
            self.client.torrents_info()
        self.assertIs(type(failure.exception), qbt.QBittorrentHTTPError)

    def test_query_inputs_are_strict(self):
        for value in (TID + "\n", "f" * 64, "f" * 39, "g" * 40, TID + "&indexes=0", b"a" * 40, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.client.torrent_files(value)
        with self.assertRaises(ValueError):
            self.client.torrents_info(include_files=1)
        with self.assertRaises(TypeError):
            self.client.torrents_info(filter="all")
        self.assertEqual(self.server.requests, [])

    def test_redirect_never_followed(self):
        self.reply(307, b"", ("Location", INFO))
        with self.assertRaises(qbt.QBittorrentHTTPError) as failure:
            self.client.login(USER, PASSWORD)
        self.assertEqual(failure.exception.status, 307)
        self.assertEqual([request[1] for request in self.server.requests], [LOGIN])

    def test_connection_failure(self):
        with patch("qbittorrent_client.http.client.HTTPConnection") as factory:
            connection = factory.return_value
            connection.connect.side_effect = ConnectionRefusedError("synthetic connection refused")
            with self.assertRaises(qbt.QBittorrentTransportError):
                self.client.login(USER, PASSWORD)
            factory.assert_called_once_with("127.0.0.1", self.server.server_port, timeout=5.0)
            connection.close.assert_called_once_with()

    def test_socket_timeout(self):
        self.reply(None)
        with self.assertRaises(qbt.QBittorrentTimeoutError):
            self.make_client(timeout=0.15).login(USER, PASSWORD)
        self.assertEqual([request[1] for request in self.server.requests], [LOGIN])

    def test_response_cap_checks_declared_length_and_accepts_exact_limit(self):
        self.assertEqual(qbt.MAX_RESPONSE_BYTES, 16 * 1024 * 1024)
        self.login()
        with patch.object(qbt, "MAX_RESPONSE_BYTES", 16):
            self.reply(body=b"[]" + b" " * 14)
            self.assertEqual(self.client.torrents_info(), [])
            for length in ("17", "9" * 5000):
                self.reply(200, b"", ("Content-Length", length))
                with patch.object(qbt.http.client.HTTPResponse, "read1") as read:
                    with self.assertRaises(qbt.QBittorrentResponseTooLargeError):
                        self.client.torrents_info()
                    read.assert_not_called()

    def test_response_cap_also_checks_actual_bytes(self):
        self.login()
        self.reply(200, b"", ("Content-Length", "2"))
        with patch.object(qbt, "MAX_RESPONSE_BYTES", 16), \
                patch.object(qbt.http.client.HTTPResponse, "read1", return_value=b"x" * 17):
            with self.assertRaises(qbt.QBittorrentResponseTooLargeError):
                self.client.torrents_info()

    def test_transfer_encoding_is_rejected(self):
        self.login()
        for body in (b"2\r\n[]XX0\r\n\r\n", b"2\r\n[]\r\n0\r\n", b"2\r\n[]\r\n0\r\n\r\n"):
            with self.subTest(body=body):
                self.reply(200, body, ("Transfer-Encoding", "chunked"))
                with self.assertRaises(qbt.QBittorrentProtocolError):
                    self.client.torrents_info()
        for encoding in ("", "identity", "chunked"):
            with self.subTest(encoding=encoding):
                self.reply(200, b"[]", ("Transfer-Encoding", encoding), ("Content-Length", "2"))
                with self.assertRaises(qbt.QBittorrentProtocolError):
                    self.client.torrents_info()

    def test_content_length_must_be_present_unique_and_decimal(self):
        self.login()
        variants = ((), ("2", "2"), ("2", "3"), ("2, 2",), ("+2",), ("-2",), ("",), ("2.0",), ("²",))
        for lengths in variants:
            with self.subTest(lengths=lengths):
                self.reply(200, b"[]", ("Connection", "close"),
                           *(("Content-Length", length) for length in lengths))
                with self.assertRaises(qbt.QBittorrentProtocolError):
                    self.client.torrents_info()

    def test_truncated_body_is_rejected_even_if_partial_body_is_valid_json(self):
        self.login()
        self.reply(200, b"[]", ("Content-Length", "3"), ("Connection", "close"))
        with self.assertRaisesRegex(qbt.QBittorrentProtocolError, "Incomplete"):
            self.client.torrents_info()

    def test_only_identity_content_encoding_is_supported(self):
        self.login()
        for encoding in ("gzip", "deflate", "identity, gzip"):
            with self.subTest(encoding=encoding):
                self.reply(200, b"[]", ("Content-Encoding", encoding))
                with self.assertRaises(qbt.QBittorrentProtocolError):
                    self.client.torrents_info()
        for encoding in ("", "identity", "Identity"):
            self.reply(200, b"[]", ("Content-Encoding", encoding))
            self.assertEqual(self.client.torrents_info(), [])

    def test_invalid_json_and_structures(self):
        self.login()
        for body in (b"not JSON", b"[\xff]", b'[{"x":{"y":1,"y":2}}]', b'[{"x":NaN}]',
                     b'[{"x":Infinity}]', b'[{"x":-Infinity}]', b'[{"x":1e400}]',
                     b"{}", b"null", b"[{}, null]", b"[[]]", b"[1]"):
            with self.subTest(body=body):
                self.reply(body=body)
                with self.assertRaises(qbt.QBittorrentProtocolError):
                    self.client.torrents_info()
        self.reply(body=b"[false]")
        with self.assertRaises(qbt.QBittorrentProtocolError):
            self.client.torrent_files(TID)
        for body in (b'[{"files":null}]', b'[{"files":[1]}]'):
            self.reply(body=body)
            with self.assertRaises(qbt.QBittorrentProtocolError):
                self.client.torrents_info(include_files=True)

    def test_logout_clears_local_state_in_success_and_failure(self):
        for status in (200, 500):
            with self.subTest(status=status):
                self.login()
                self.reply(status)
                if status == 200:
                    self.client.logout()
                else:
                    with self.assertRaises(qbt.QBittorrentHTTPError):
                        self.client.logout()
                method, path, headers, _ = self.server.requests[-1]
                self.assertEqual((method, path, headers["Cookie"]), ("POST", LOGOUT, SID))
                with self.assertRaises(qbt.QBittorrentNotLoggedInError):
                    self.client.torrents_info()
                count = len(self.server.requests)
                self.client.close()
                self.assertEqual(len(self.server.requests), count)

    def test_context_manager_keeps_primary_exception(self):
        self.login()
        self.reply(500)
        with self.assertRaisesRegex(RuntimeError, "primary failure"):
            with self.client:
                raise RuntimeError("primary failure")
        with self.assertRaises(qbt.QBittorrentNotLoggedInError):
            self.client.torrents_info()
        self.login()
        self.reply(500)
        with self.assertRaises(qbt.QBittorrentHTTPError):
            with self.client:
                pass

    def test_repeated_login_is_rejected_locally_and_preserves_session(self):
        self.login()
        with self.assertRaises(qbt.QBittorrentAlreadyLoggedInError):
            self.client.login(USER, PASSWORD)
        self.assertEqual([request[1] for request in self.server.requests], [LOGIN, VERSION, WEBAPI])
        self.reply(body=b"[]")
        self.assertEqual(self.client.torrents_info(), [])
        self.assertEqual(self.server.requests[-1][2]["Cookie"], SID)

    def test_explicit_logout_allows_fresh_login_without_old_cookie(self):
        self.login()
        self.reply()
        self.client.logout()
        next_sid = "QBT_SID_43210=next-synthetic"
        self.login_reply(cookie=next_sid + "; Path=/; HttpOnly")
        self.client.login(USER, PASSWORD)
        self.assertEqual([(path, headers.get("Cookie")) for _, path, headers, _ in self.server.requests[-4:]],
                         [(LOGOUT, SID), (LOGIN, None), (VERSION, next_sid), (WEBAPI, next_sid)])

    def test_client_sessions_are_isolated(self):
        self.login()
        other = self.make_client()
        other_sid = "QBT_SID_43210=other-synthetic"
        self.login_reply(cookie=other_sid + "; Path=/; HttpOnly")
        other.login(USER, PASSWORD)
        self.reply()
        self.client.close()
        self.reply(body=b"[]")
        self.assertEqual(other.torrents_info(), [])
        self.assertEqual([r[2].get("Cookie") for r in self.server.requests],
                         [None, SID, SID, None, other_sid, other_sid, SID, other_sid])

    def test_errors_do_not_echo_secrets_or_raw_responses(self):
        self.login()
        marker = "synthetic-raw-torrent-response"
        for status, err in ((200, qbt.QBittorrentProtocolError), (403, qbt.QBittorrentPermissionError)):
            self.reply(status, f"{marker} {PASSWORD} {SID} {TID}".encode("utf-8"))
            try:
                self.client.torrent_files(TID)
            except err as exc:
                rendered = str(exc) + repr(exc) + traceback.format_exc() + repr(self.client)
                for sensitive in (marker, USER, PASSWORD, SID, TID, "Authorization:", "Cookie:"):
                    self.assertNotIn(sensitive, rendered)
            else:
                self.fail("Expected a safe error")
