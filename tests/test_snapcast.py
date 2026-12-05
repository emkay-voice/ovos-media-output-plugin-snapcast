import json
import shutil
import socket
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ovos_media_output_plugin_snapcast import SnapcastOutputs


class Snapserver:
    """Snapcast's JSON-RPC over http, and a tcp source that counts what it gets."""

    def __init__(self):
        self.calls = []
        self.groups = [
            {"id": "g-stue", "name": "Stue", "stream_id": "Spotify", "muted": False,
             "clients": [{"id": "c1", "connected": True, "host": {"name": "pi-stue"},
                          "config": {"name": "", "volume": {"percent": 40, "muted": False}}},
                         {"id": "c2", "connected": True, "host": {"name": "pi-stue2"},
                          "config": {"name": "Hylde", "volume": {"percent": 60, "muted": False}}}]},
            {"id": "g-empty", "name": "", "stream_id": "Spotify", "clients": []},
        ]
        self.streams = [{"id": "Spotify", "uri": {"query": {"name": "Spotify"}}},
                        {"id": "OVOS", "uri": {"query": {"name": "OVOS"}}}]
        self.received = 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.calls.append((req["method"], req["params"]))
                result = {}
                if req["method"] == "Server.GetStatus":
                    result = {"server": {"groups": server.groups, "streams": server.streams}}
                elif req["method"] == "Group.SetStream":
                    for g in server.groups:
                        if g["id"] == req["params"]["id"]:
                            g["stream_id"] = req["params"]["stream_id"]
                elif req["method"] == "Client.SetVolume":
                    for g in server.groups:
                        for c in g["clients"]:
                            if c["id"] == req["params"]["id"]:
                                c["config"]["volume"] = req["params"]["volume"]
                body = json.dumps({"id": req["id"], "jsonrpc": "2.0", "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.source = socket.socket()
        self.source.bind(("127.0.0.1", 0))
        self.source.listen(1)
        threading.Thread(target=self._take, daemon=True).start()

    def _take(self):
        try:
            conn, _ = self.source.accept()
        except OSError:
            return
        while True:
            data = conn.recv(65536)
            if not data:
                break
            self.received += len(data)

    def config(self):
        return {"host": "127.0.0.1", "port": self.http.server_port,
                "stream_port": self.source.getsockname()[1]}

    def close(self):
        self.http.shutdown()
        self.source.close()


@pytest.fixture
def snap():
    s = Snapserver()
    yield s
    s.close()


def test_groups_are_outputs_in_their_rooms(snap):
    plugin = SnapcastOutputs(snap.config(), poll=False)
    plugin.refresh()
    assert plugin.outputs() == [{"id": "g-stue", "name": "Stue", "room": "Stue", "state": "idle", "volume": 0.5}]
    assert plugin.status()["ok"]


def test_no_server_is_said(snap):
    plugin = SnapcastOutputs({"host": "127.0.0.1", "port": 9}, poll=False)
    plugin.refresh()
    assert plugin.outputs() == [] and not plugin.status()["ok"]
    assert SnapcastOutputs({}, poll=False).status()["error"] == "no_host"


def test_volume_for_every_client(snap):
    plugin = SnapcastOutputs(snap.config(), poll=False)
    plugin.refresh()
    plugin.set_volume("g-stue", 0.3)
    assert [p["volume"]["percent"] for m, p in snap.calls if m == "Client.SetVolume"] == [30, 30]
    assert plugin.state("g-stue")["volume"] == 0.3


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is needed")
def test_play_feeds_the_source_and_stop_switches_back(snap, tmp_path):
    song = tmp_path / "song.wav"
    with wave.open(str(song), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\0\0" * 2 * 48000 * 3)
    plugin = SnapcastOutputs(snap.config(), poll=False)
    plugin.refresh()
    plugin.play("g-stue", str(song), {"title": "Stilhed"})
    assert ("Group.SetStream", {"id": "g-stue", "stream_id": "OVOS"}) in snap.calls
    assert plugin.state("g-stue")["state"] == "playing"
    time.sleep(1.5)
    assert snap.received > 0
    plugin.control("g-stue", "pause")
    assert plugin.state("g-stue")["state"] == "paused"
    plugin.control("g-stue", "resume")
    plugin.control("g-stue", "stop")
    assert snap.calls[-2] == ("Group.SetStream", {"id": "g-stue", "stream_id": "Spotify"})
    assert plugin.feed is None and plugin.state("g-stue")["state"] == "idle"


def test_no_source_by_that_name(snap):
    from ovos_phal_plugin_media_output import OutputError
    plugin = SnapcastOutputs({**snap.config(), "stream": "Nope"}, poll=False)
    plugin.refresh()
    with pytest.raises(OutputError) as e:
        plugin.play("g-stue", "http://x/a.mp3", {})
    assert e.value.code == "failed"
