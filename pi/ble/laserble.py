#!/usr/bin/env python3
"""Bluetooth bridge for the laser page.

The tablet's browser connects over Bluetooth Low Energy (Web Bluetooth) and sends
small JSON requests. Each request is relayed to the laser web app running on this
Pi (http://127.0.0.1/api/...) and the answer is sent back over Bluetooth.

Wire format (both directions), one message at a time:
  every packet = 1 flag byte + data
  flag bit 0 (0x01) = more packets follow, bit 1 (0x02) = first packet of a message
Requests are gzip-compressed JSON; responses are plain UTF-8 JSON.
"""
import asyncio
import gzip
import json
import logging
import os
import secrets
import urllib.error
import urllib.request

from bless import BlessServer, GATTAttributePermissions, GATTCharacteristicProperties

SERVICE = "7e2a0001-5a1e-4c3b-9f1a-6c6173657270"
RX = "7e2a0002-5a1e-4c3b-9f1a-6c6173657270"   # tablet -> Pi (write)
TX = "7e2a0003-5a1e-4c3b-9f1a-6c6173657270"   # Pi -> tablet (notify)
NAME = "LaserPi"
API = "http://127.0.0.1"
NOTIFY_CHUNK = 19          # safe with the smallest Bluetooth packet size
MAX_MESSAGE = 4 * 1024 * 1024  # biggest compressed request accepted (a design upload)
API_TIMEOUT = 70           # longer than the slowest app request (upload: up to ~50s), shorter than the page's 90s
ALLOWED = {
    ("GET", "/api/status"), ("POST", "/api/upload"), ("POST", "/api/outline"),
    ("POST", "/api/start"), ("POST", "/api/stop"), ("POST", "/api/home"),
    ("POST", "/api/mode"),
    ("GET", "/api/recent"), ("POST", "/api/recent/load"),
    ("POST", "/api/place"), ("POST", "/api/problem/clear"),
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("laserble")


def call_api(req):
    """Relay one request to the local laser web app. Runs in a worker thread."""
    method, path = req.get("method", "GET"), req.get("path", "")
    if (method, path) not in ALLOWED:
        return 404, {"error": "Unknown action."}
    headers, data = {}, None
    if path == "/api/upload":
        boundary = "laserble" + secrets.token_hex(8)
        name = os.path.basename(req.get("name") or "design.svg").replace('"', "")
        svg = (req.get("svg") or "").encode()
        data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
                f"Content-Type: image/svg+xml\r\n\r\n").encode() + svg + f"\r\n--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif method == "POST":
        data = json.dumps(req.get("json") or {}).encode()
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=API_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": "Something went wrong."}
    except Exception as e:  # laser page not running, etc.
        log.warning("api error: %s", e)
        return 503, {"error": "The laser software isn't ready yet. Wait a moment and try again."}


class Bridge:
    def __init__(self, loop):
        self.loop = loop
        self.buf = bytearray()
        self.busy = asyncio.Lock()
        self.server = BlessServer(name=NAME, loop=loop)
        self.server.read_request_func = self.on_read
        self.server.write_request_func = self.on_write

    async def start(self):
        await self.server.add_new_service(SERVICE)
        await self.server.add_new_characteristic(
            SERVICE, RX,
            GATTCharacteristicProperties.write | GATTCharacteristicProperties.write_without_response,
            None, GATTAttributePermissions.writeable)
        await self.server.add_new_characteristic(
            SERVICE, TX,
            GATTCharacteristicProperties.read | GATTCharacteristicProperties.notify,
            None, GATTAttributePermissions.readable)
        await self.server.start()
        log.info("advertising as %s", NAME)

    def on_read(self, characteristic, **kwargs):
        return characteristic.value

    def on_write(self, characteristic, value, **kwargs):
        value = bytes(value)
        if not value:
            return
        flag, data = value[0], value[1:]
        if flag & 0x02:
            self.buf = bytearray()
        self.buf += data
        if len(self.buf) > MAX_MESSAGE:  # a sender that never finishes: drop it instead of filling memory
            self.buf = bytearray()
            asyncio.ensure_future(self.send(json.dumps({"id": None, "status": 413, "body": {
                "error": "That file is too big to send over Bluetooth."}}).encode()), loop=self.loop)
            return
        if not flag & 0x01:
            msg, self.buf = bytes(self.buf), bytearray()
            asyncio.ensure_future(self.handle(msg), loop=self.loop)

    async def handle(self, raw):
        async with self.busy:
            req_id = None
            try:
                req = json.loads(gzip.decompress(raw))
            except Exception:
                status, body = 400, {"error": "Message got garbled over Bluetooth. Try again."}
            else:
                req_id = req.get("id")  # echoed back so the page never mixes up answers
                status, body = await self.loop.run_in_executor(None, call_api, req)
                log.info("%s %s -> %s", req.get("method"), req.get("path"), status)
            await self.send(json.dumps({"id": req_id, "status": status, "body": body}).encode())

    async def send(self, payload):
        tx = self.server.get_characteristic(TX)
        chunks = [payload[i:i + NOTIFY_CHUNK] for i in range(0, len(payload), NOTIFY_CHUNK)] or [b""]
        for n, chunk in enumerate(chunks):
            flag = (0x02 if n == 0 else 0) | (0x01 if n < len(chunks) - 1 else 0)
            tx.value = bytearray([flag]) + chunk
            self.server.update_value(SERVICE, TX)
            await asyncio.sleep(0.008)


async def main():
    loop = asyncio.get_running_loop()
    bridge = Bridge(loop)
    await bridge.start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
