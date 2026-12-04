"""A pretend YouTube that speaks the resumable upload protocol. No network."""

import json
import re
from urllib.parse import parse_qs, urlsplit

import httplib2

CHANNEL = "UCtestchannel0000000000a"
VIDEO_ID = "testVideo01"


def reply(status, body=None, **headers):
    response = httplib2.Response({"status": str(status), **headers})
    content = b"" if body is None else json.dumps(body).encode()
    return response, content


def error(status, reason, message="refused"):
    return reply(status, {"error": {"code": status, "message": message,
                                    "errors": [{"reason": reason}]}})


class FakeYouTube:
    """Used as the transport. ``script`` replaces the answer to chosen calls.

    script maps a call number (from 1) to an exception to raise, a ready reply,
    or a function(fake, normal_answer) that returns a reply.
    """

    def __init__(self, script=None, channel=CHANNEL, status_changes=None):
        self.script = dict(script or {})
        self.channel = channel
        self.status_changes = status_changes or {}
        self.calls = []
        self.metadata = None
        self.sessions = {}  # address -> bytearray received
        self.details = {}   # address -> metadata sent for it
        self.finished = {}  # address -> video ID
        self.videos = []
        self.thumbnails = []

    def request(self, uri, method="GET", body=None, headers=None, **_):
        headers = headers or {}
        if hasattr(body, "read"):
            body = body.read()
        self.calls.append((method, uri, headers.get("Content-Range")))
        planned = self.script.pop(len(self.calls), None)
        if isinstance(planned, BaseException):
            raise planned
        if isinstance(planned, tuple):
            return planned

        def normal():
            return self._answer(uri, method, body, headers)

        return planned(self, normal) if planned else normal()

    def _answer(self, uri, method, body, headers):
        path = urlsplit(uri).path
        if method == "POST" and path.endswith("/thumbnails/set"):
            video = parse_qs(urlsplit(uri).query)["videoId"][0]
            self.thumbnails.append((video, body))
            return reply(200, {"items": []})
        if method == "POST" and path.endswith("/videos"):
            self.metadata = json.loads(body)
            address = f"https://upload.test/session/{len(self.sessions) + 1}"
            self.sessions[address] = bytearray()
            self.details[address] = self.metadata
            return reply(200, location=address)
        if method == "PUT" and uri in self.sessions:
            return self._receive(uri, body, headers["Content-Range"])
        return error(404, "notFound")

    def _receive(self, uri, body, content_range):
        data = self.sessions[uri]
        total = int(content_range.rsplit("/", 1)[1])
        sent = re.match(r"bytes (\d+)-(\d+)/", content_range)
        if sent:
            start, end = int(sent[1]), int(sent[2])
            assert start == len(data), "chunk does not continue where we stopped"
            assert len(body) == end - start + 1
            data.extend(body)
        if len(data) == total:
            if uri not in self.finished:
                self.videos.append(bytes(data))
                self.finished[uri] = f"testVideo{len(self.videos):02d}"
            status = {**self.details[uri]["status"], "uploadStatus": "uploaded",
                      **self.status_changes}
            return reply(200, {"id": self.finished[uri], "status": status,
                               "snippet": {"channelId": self.channel}})
        if data:
            return reply(308, range=f"bytes=0-{len(data) - 1}")
        return reply(308)
