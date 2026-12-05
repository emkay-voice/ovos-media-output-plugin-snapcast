"""A Snapcast server's groups as the house's speakers (ovos-PHAL-plugin-media-output).

Each Snapcast group is an output, in the room its name says ("Stue"). To play
an address in a group, ffmpeg fetches it and sends it, decoded, to a tcp
source of the server's, and the group is switched to that source; stop
switches it back to what it played before. The server is spoken to with its
JSON-RPC over http.

The server needs the source, in snapserver.conf:

    [stream]
    source = tcp://0.0.0.0:4953?name=OVOS&mode=server

Configuration (the manager's "plugins": {"snapcast": {...}}):

    "host": "192.168.1.20",   # the Snapcast server
    "port": 1780,             # its http (JSON-RPC) port
    "stream_port": 4953,      # the tcp source's port
    "stream": "OVOS"          # the tcp source's name

One source, one thing playing: playing in a second group sends the new music
to both.
"""
from __future__ import annotations

import json
import shutil
import signal
import subprocess
import threading
import urllib.request
from typing import Any, Optional

from ovos_phal_plugin_media_output import OutputError, OutputPlugin
from ovos_utils.log import LOG

POLL_SECONDS = 10
TIMEOUT = 4
#: snapserver's default sample format
FORMAT = ["-f", "s16le", "-ar", "48000", "-ac", "2"]


class SnapcastOutputs(OutputPlugin):
    name = "snapcast"
    display_name = "Snapcast"

    def __init__(self, config: Optional[dict] = None, bus=None, poll: bool = True):
        super().__init__(config, bus)
        self.host = str(self.config.get("host") or "").strip()
        self.port = int(self.config.get("port") or 1780)
        self.stream_port = int(self.config.get("stream_port") or 4953)
        self.stream = str(self.config.get("stream") or "OVOS")
        self.lock = threading.RLock()
        self.server: dict[str, Any] = {}           # the last Server.GetStatus
        self.ok = False
        self.error = "" if self.host else "no_host"
        self.feed: Optional[subprocess.Popen] = None
        self.paused = False
        self.groups_playing: dict[str, str] = {}   # group id -> the stream it played before
        self._id = 0
        self.stopping = threading.Event()
        if poll and self.host:
            try:
                threading.Thread(target=self._poll_loop, name="snapcast", daemon=True).start()
            except RuntimeError as e:
                LOG.info(f"snapcast: no polling here ({e})")

    # ---- the server ------------------------------------------------------------------
    def rpc(self, method: str, params: Optional[dict] = None) -> Any:
        if not self.host:
            raise OutputError("unavailable", "no Snapcast server set")
        with self.lock:
            self._id += 1
            body = json.dumps({"id": self._id, "jsonrpc": "2.0", "method": method,
                               "params": params or {}}).encode()
        request = urllib.request.Request(f"http://{self.host}:{self.port}/jsonrpc", data=body,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
                data = json.loads(answer.read())
        except Exception as e:
            raise OutputError("unavailable", f"Snapcast: {e}") from e
        if data.get("error"):
            raise OutputError("failed", str(data["error"].get("message") or data["error"]))
        return data.get("result")

    def refresh(self) -> None:
        try:
            server = (self.rpc("Server.GetStatus") or {}).get("server") or {}
            self.ok, self.error = True, ""
        except OutputError as e:
            server = {}
            self.ok, self.error = False, str(e)
        before = self._shape(self.server)
        self.server = server
        if self._shape(server) != before:
            self.on_changed()

    @staticmethod
    def _shape(server: dict) -> list:
        return [(g.get("id"), g.get("name"), g.get("stream_id"),
                 tuple(c.get("id") for c in g.get("clients") or []))
                for g in server.get("groups") or []]

    def _poll_loop(self) -> None:
        while not self.stopping.is_set():
            self.refresh()
            self.stopping.wait(POLL_SECONDS)

    # ---- the outputs -----------------------------------------------------------------
    def _groups(self) -> list[dict[str, Any]]:
        return [g for g in self.server.get("groups") or [] if g.get("clients")]

    def _group(self, output_id: str) -> dict[str, Any]:
        group = next((g for g in self._groups() if g.get("id") == output_id), None)
        if group is None:
            self.refresh()
            group = next((g for g in self._groups() if g.get("id") == output_id), None)
        if group is None:
            raise OutputError("not_found", output_id)
        return group

    @staticmethod
    def _client_name(c: dict) -> str:
        return ((c.get("config") or {}).get("name") or (c.get("host") or {}).get("name")
                or c.get("id") or "")

    def _volume(self, group: dict) -> Optional[float]:
        levels = [((c.get("config") or {}).get("volume") or {}).get("percent")
                  for c in group.get("clients") or [] if c.get("connected")]
        levels = [v for v in levels if isinstance(v, (int, float))]
        return round(sum(levels) / len(levels) / 100, 3) if levels else None

    def _state(self, group: dict) -> str:
        if not any(c.get("connected") for c in group.get("clients") or []):
            return "unavailable"
        if group.get("id") in self.groups_playing and self._feeding():
            return "paused" if self.paused else "playing"
        return "idle"

    def outputs(self) -> list[dict[str, Any]]:
        out = []
        for g in self._groups():
            names = ", ".join(self._client_name(c) for c in g.get("clients") or [])
            out.append({"id": g["id"], "name": g.get("name") or names, "room": g.get("name") or "",
                        "state": self._state(g), "volume": self._volume(g)})
        return out

    # ---- playing -----------------------------------------------------------------------
    def _feeding(self) -> bool:
        return self.feed is not None and self.feed.poll() is None

    def _stream_id(self) -> str:
        for s in self.server.get("streams") or []:
            query = ((s.get("uri") or {}).get("query") or {})
            if s.get("id") == self.stream or query.get("name") == self.stream:
                return s["id"]
        raise OutputError("failed", f"the Snapcast server has no source named {self.stream}")

    def _start_feed(self, uri: str) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise OutputError("failed", "ffmpeg is needed to play on Snapcast")
        self._stop_feed()
        command = [ffmpeg, "-nostdin", "-loglevel", "error", "-re", "-i", uri, *FORMAT,
                   f"tcp://{self.host}:{self.stream_port}"]
        self.feed = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)
        self.paused = False

    def _stop_feed(self) -> None:
        if self.feed is not None:
            if self.paused:
                self._signal(signal.SIGCONT)
            try:
                self.feed.terminate()
                self.feed.wait(timeout=3)
            except Exception:
                try:
                    self.feed.kill()
                except Exception:
                    pass
        self.feed = None
        self.paused = False

    def _signal(self, sig) -> None:
        try:
            if self._feeding():
                self.feed.send_signal(sig)
        except Exception as e:
            LOG.debug(f"snapcast: signal: {e}")

    def play(self, output_id: str, uri: str, meta: dict[str, Any]) -> None:
        group = self._group(output_id)
        stream_id = self._stream_id()
        self._start_feed(uri)
        if group.get("stream_id") != stream_id:
            self.groups_playing.setdefault(output_id, group.get("stream_id") or "")
            self.rpc("Group.SetStream", {"id": output_id, "stream_id": stream_id})
        else:
            self.groups_playing.setdefault(output_id, "")
        if group.get("muted"):
            self.rpc("Group.SetMute", {"id": output_id, "mute": False})
        self.refresh()

    def control(self, output_id: str, action: str) -> None:
        self._group(output_id)
        if action == "pause":
            if self._feeding() and not self.paused:
                self._signal(signal.SIGSTOP)
                self.paused = True
        elif action == "resume":
            if self.paused:
                self._signal(signal.SIGCONT)
                self.paused = False
        elif action == "stop":
            before = self.groups_playing.pop(output_id, None)
            if before:
                try:
                    self.rpc("Group.SetStream", {"id": output_id, "stream_id": before})
                except OutputError as e:
                    LOG.debug(f"snapcast: back to {before}: {e}")
            if not self.groups_playing:
                self._stop_feed()
            self.refresh()
        else:
            raise OutputError("invalid", action)

    def set_volume(self, output_id: str, volume: float) -> None:
        group = self._group(output_id)
        percent = max(0, min(round(float(volume) * 100), 100))
        for c in group.get("clients") or []:
            self.rpc("Client.SetVolume", {"id": c["id"], "volume": {"percent": percent, "muted": False}})
        self.refresh()

    def state(self, output_id: str) -> dict[str, Any]:
        group = self._group(output_id)
        return {"state": self._state(group), "volume": self._volume(group)}

    def status(self) -> dict[str, Any]:
        return {"ok": self.ok, "error": self.error, "host": self.host}

    def shutdown(self) -> None:
        self.stopping.set()
        for gid in list(self.groups_playing):
            try:
                self.control(gid, "stop")
            except OutputError:
                pass
        self._stop_feed()
