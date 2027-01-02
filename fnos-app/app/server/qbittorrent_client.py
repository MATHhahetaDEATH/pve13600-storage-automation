"""Loopback-only client for the qBittorrent v5.3.2 read API."""

import http.client
import json
import math
import re
import time
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlencode

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_HOST = "127.0.0.1"
_APP_VERSION, _WEBAPI_VERSION = "v5.3.2", "2.16.2"
_LOGIN = "/api/v2/auth/login"
_LOGOUT = "/api/v2/auth/logout"
_VERSION = "/api/v2/app/version"
_WEBAPI = "/api/v2/app/webapiVersion"
_INFO = "/api/v2/torrents/info"
_FILES = "/api/v2/torrents/files"
_TORRENT_ID = re.compile(r"[0-9a-fA-F]{40}")
_SID_NAME = re.compile(r"QBT_SID_([1-9][0-9]{0,4})")
_COOKIE_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+")


class QBittorrentError(Exception):
    """The qBittorrent operation did not succeed."""


class QBittorrentHTTPError(QBittorrentError):
    def __init__(self, status: int, message: str = "Unexpected qBittorrent HTTP status."):
        self.status = status
        super().__init__(f"{message} (HTTP {status})")


class QBittorrentAuthenticationError(QBittorrentHTTPError):
    pass


class QBittorrentPermissionError(QBittorrentHTTPError):
    pass


class QBittorrentTorrentNotFoundError(QBittorrentHTTPError):
    pass


class QBittorrentNotLoggedInError(QBittorrentError):
    pass


class QBittorrentAlreadyLoggedInError(QBittorrentError):
    pass


class QBittorrentTransportError(QBittorrentError):
    pass


class QBittorrentTimeoutError(QBittorrentTransportError):
    pass


class QBittorrentUnsupportedVersionError(QBittorrentError):
    pass


class QBittorrentResponseTooLargeError(QBittorrentError):
    pass


class QBittorrentProtocolError(QBittorrentError):
    pass


def _session_cookie(headers: list[str]) -> str:
    # The suffix is the server's configured port, which can differ from the
    # host port. Use the actual name sent by the server, never a guessed name.
    candidates = [header for header in headers if header.lstrip().startswith("QBT_SID_")]
    if len(candidates) != 1:
        raise QBittorrentProtocolError("Missing or ambiguous qBittorrent session cookie.")

    header = candidates[0].strip()
    pair = header.split(";", 1)[0].rstrip()
    name, _, value = pair.partition("=")
    match = _SID_NAME.fullmatch(name)
    if not match or int(match[1]) > 65535 or not _COOKIE_VALUE.fullmatch(value):
        raise QBittorrentProtocolError("Invalid qBittorrent session cookie.")
    parsed = SimpleCookie()
    try:
        parsed.load(header)
    except CookieError:
        raise QBittorrentProtocolError("Invalid qBittorrent session cookie.") from None
    if parsed.keys() != {name} or parsed[name].value != value:
        raise QBittorrentProtocolError("Invalid qBittorrent session cookie.")
    morsel = parsed[name]
    if morsel["path"] != "/" or morsel["domain"] or morsel["secure"]:
        raise QBittorrentProtocolError("Invalid qBittorrent session cookie scope.")
    try:
        if morsel["max-age"]:
            active = bool(re.fullmatch(r"[1-9][0-9]*", morsel["max-age"]))
        elif morsel["expires"]:
            expiry = parsedate_to_datetime(morsel["expires"])
            active = expiry.tzinfo is not None and expiry.timestamp() > time.time()
        else:
            active = True
    except (ValueError, OverflowError, OSError):
        raise QBittorrentProtocolError("Invalid qBittorrent session cookie expiry.") from None
    if not active:
        raise QBittorrentProtocolError("Inactive qBittorrent session cookie.")
    return pair


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise QBittorrentProtocolError("Duplicate qBittorrent JSON object key.")
        result[key] = value
    return result


def _reject_constant(_value):
    raise QBittorrentProtocolError("Non-finite qBittorrent JSON number.")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        _reject_constant(value)
    return number


def _object_list(body: bytes) -> list[dict]:
    try:
        result = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object,
                            parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        raise QBittorrentProtocolError("Invalid qBittorrent JSON response.") from None
    if not _is_object_list(result):
        raise QBittorrentProtocolError("Expected a qBittorrent JSON array of objects.")
    return result


def _is_object_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


class QBittorrentClient:
    """Explicit session lifecycle. Use one instance per sequential caller."""

    def __init__(self, *, port: int = 8080, timeout: float = 5.0):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("qBittorrent port must be an integer from 1 to 65535.")
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise ValueError("qBittorrent timeout must be positive and at most 60 seconds.")
        self._port = port
        self._timeout = timeout
        self._cookie: str | None = None

    def login(self, username: str, password: str) -> None:
        """Start a fresh session and verify both versions before publishing it."""
        if self._cookie is not None:
            raise QBittorrentAlreadyLoggedInError("Log out before starting another qBittorrent session.")
        if type(username) is not str or type(password) is not str:
            raise ValueError("qBittorrent credentials must be strings.")
        try:
            form = urlencode({"username": username, "password": password}).encode("ascii")
        except UnicodeError:
            raise ValueError("qBittorrent credentials must be UTF-8 encodable.") from None
        _, cookies = self._request("POST", _LOGIN, expected=204, form=form)
        cookie = _session_cookie(cookies)
        try:
            version, _ = self._request("GET", _VERSION, cookie=cookie)
            webapi, _ = self._request("GET", _WEBAPI, cookie=cookie)
            if (version, webapi) != (_APP_VERSION.encode("ascii"), _WEBAPI_VERSION.encode("ascii")):
                raise QBittorrentUnsupportedVersionError("Unsupported qBittorrent/Web API version pair.")
        except (QBittorrentAuthenticationError, QBittorrentPermissionError):
            raise
        except QBittorrentError:
            try:
                self._request("POST", _LOGOUT, cookie=cookie)
            except QBittorrentError:
                pass
            raise
        self._cookie = cookie

    def app_version(self) -> str:
        """Return the application version verified at login."""
        self._require_session()
        return _APP_VERSION

    def webapi_version(self) -> str:
        """Return the Web API version verified at login."""
        self._require_session()
        return _WEBAPI_VERSION

    def torrents_info(self, *, include_files: bool = False) -> list[dict]:
        if type(include_files) is not bool:
            raise ValueError("include_files must be a boolean.")
        path = _INFO + "?includeFiles=true" if include_files else _INFO
        body, _ = self._request("GET", path, cookie=self._require_session())
        torrents = _object_list(body)
        if any("files" in torrent and not _is_object_list(torrent["files"]) for torrent in torrents):
            raise QBittorrentProtocolError("Invalid embedded qBittorrent file list.")
        return torrents

    def torrent_files(self, torrent_id: str) -> list[dict]:
        if type(torrent_id) is not str or not _TORRENT_ID.fullmatch(torrent_id):
            raise ValueError("Torrent ID must be exactly 40 hexadecimal characters.")
        body, _ = self._request("GET", _FILES + "?hash=" + torrent_id.lower(),
                                cookie=self._require_session())
        return _object_list(body)

    def logout(self) -> None:
        """Clear the local session even if the remote logout fails."""
        cookie, self._cookie = self._cookie, None
        if cookie is not None:
            self._request("POST", _LOGOUT, cookie=cookie)

    close = logout

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            self.close()
        except QBittorrentError:
            if exc_type is None:
                raise

    def _require_session(self) -> str:
        if self._cookie is None:
            raise QBittorrentNotLoggedInError("No verified qBittorrent session.")
        return self._cookie

    def _request(self, method, path, *, expected=200, cookie=None, form=None):
        authority = f"{_HOST}:{self._port}"
        origin = f"http://{authority}"
        headers = {"Host": authority, "Origin": origin, "Referer": origin + "/", "Connection": "close"}
        if cookie is not None:
            headers["Cookie"] = cookie
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        deadline = time.monotonic() + self._timeout

        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError
            return budget

        connection = http.client.HTTPConnection(_HOST, self._port, timeout=self._timeout)
        try:
            connection.connect()
            peer = connection.sock
            peer.settimeout(remaining())
            connection.request(method, path, body=form, headers=headers)
            peer.settimeout(remaining())
            with connection.getresponse() as response:
                self._check_status(response.status, expected, path)
                if expected == 204:
                    if (response.headers.get_all("Content-Length", []) not in ([], ["0"])
                            or response.headers.get_all("Transfer-Encoding")):
                        raise QBittorrentProtocolError("Invalid qBittorrent 204 response framing.")
                    # 204 has no HTTP body. Also reject extra bytes already
                    # available without waiting for an EOF on a persistent peer.
                    peer.setblocking(False)
                    if response.fp.peek(1):
                        raise QBittorrentProtocolError("Unexpected payload after qBittorrent 204 response.")
                    remaining()
                    return b"", response.headers.get_all("Set-Cookie", [])
                return self._read_body(response, peer, remaining), []
        except TimeoutError:
            raise QBittorrentTimeoutError("qBittorrent request timed out.") from None
        except http.client.RemoteDisconnected:
            raise QBittorrentTransportError("qBittorrent disconnected before responding.") from None
        except OSError:
            raise QBittorrentTransportError("qBittorrent connection failed.") from None
        except (http.client.HTTPException, ValueError):
            raise QBittorrentProtocolError("Invalid qBittorrent HTTP response.") from None
        finally:
            connection.close()

    def _check_status(self, status, expected, path):
        if status == expected:
            return
        if status in (401, 403):
            self._cookie = None
        if status == 401:
            raise QBittorrentAuthenticationError(status, "Authentication or WebUI security check failed.")
        if status == 403:
            raise QBittorrentPermissionError(status, "Access denied, session invalid, or login temporarily banned.")
        if status == 404 and path.startswith(_FILES + "?"):
            raise QBittorrentTorrentNotFoundError(status, "Torrent not found.")
        raise QBittorrentHTTPError(status)

    @staticmethod
    def _read_body(response, peer, remaining):
        headers = response.headers
        lengths = headers.get_all("Content-Length", [])
        if (headers.defects or headers.get_all("Transfer-Encoding") is not None
                or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0].strip(" \t"))):
            raise QBittorrentProtocolError("Invalid qBittorrent HTTP body framing.")
        # Bound the decimal value before conversion, even for huge headers.
        declared = lengths[0].strip(" \t").lstrip("0") or "0"
        limit = str(MAX_RESPONSE_BYTES)
        if (len(declared), declared) > (len(limit), limit):
            raise QBittorrentResponseTooLargeError("qBittorrent declared response exceeded the size limit.")
        size = int(declared)
        if response.length != size:
            raise QBittorrentProtocolError("Invalid qBittorrent HTTP body framing.")

        codings = headers.get_all("Content-Encoding", [])
        if len(codings) > 1 or any(coding.strip(" \t").lower() not in ("", "identity") for coding in codings):
            raise QBittorrentProtocolError("Unsupported qBittorrent HTTP content encoding.")

        body = bytearray()
        while len(body) < size:
            peer.settimeout(remaining())
            chunk = response.read1(min(65536, size - len(body)))
            if not chunk:
                raise QBittorrentProtocolError("Incomplete qBittorrent HTTP body.")
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise QBittorrentResponseTooLargeError("qBittorrent response exceeded the size limit.")
        remaining()
        return bytes(body)
