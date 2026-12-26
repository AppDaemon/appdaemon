import asyncio
import json

import aiohttp
from aiohttp import web

from appdaemon import utils as utils


class OutboundMessageTooLarge(Exception):
    pass


class WSHandler:
    def __init__(self, ADStream, app, path, ad):
        self.AD = ad
        self.ADStream = ADStream
        self.app = app

        self.logger = ad.logging.get_child("_stream")
        self.access = ad.logging.get_access()

        self.app.router.add_get(path, self.wshandler)

    async def wshandler(self, request):
        #
        # We have a connection
        #
        # Add handler
        return await self.ADStream.on_connect(request)

    def makeStream(self, ad, request, **kwargs):
        return WSStream(ad, request, **kwargs)


class WSStream:
    def __init__(self, ad, request, **kwargs):
        self.request = request
        self.on_message = kwargs["on_message"]
        self.on_disconnect = kwargs["on_disconnect"]

        self.logger = ad.logging.get_child("_stream")
        self.access = ad.logging.get_access()
        self.ws = None
        self.client_name = kwargs.get("client_name")
        self.compress = True
        self.max_outbound_bytes = None

    def set_client_name(self, client_name):
        self.client_name = client_name

    async def run(self):
        self.lock = asyncio.Lock()
        self.ws = web.WebSocketResponse(compress=self.compress)
        await self.ws.prepare(self.request)

        try:
            while True:
                msg = await self.ws.receive()
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        msg = json.loads(msg.data)
                        await self.on_message(msg)
                    except ValueError:
                        self.logger.warning("Unexpected error in JSON conversion when receiving from stream")
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    self.access.info("WebSocket connection closed with an error")
                    break
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                    break
        except Exception as error:
            self.logger.debug("-" * 60)
            self.logger.debug("Unexpected client disconnection: %s", type(error).__name__)
            self.logger.debug("-" * 60)
            self.logger.debug("-" * 60)
        finally:
            try:
                await self.on_disconnect()
            finally:
                self.logger.debug("Closing websocket ...")
                await self.ws.close()
                self.logger.debug("Done")
        return self.ws

    async def sendclient(self, data, *, guard=None, strict=False):
        if self.ws is None:
            raise RuntimeError("WebSocket is not initialized")
        try:
            async with self.lock:
                if guard is None:
                    await self.ws.send_json(data, dumps=utils.convert_json)
                else:
                    if not guard():
                        return
                    serialized = utils.convert_json(data)
                    if self.max_outbound_bytes is not None and len(serialized.encode("utf-8")) > self.max_outbound_bytes:
                        raise OutboundMessageTooLarge
                    if guard():
                        await self.ws.send_str(serialized)

        except OutboundMessageTooLarge:
            raise
        except TypeError:
            if strict:
                raise
            self.logger.debug("-" * 60)
            self.logger.warning("Unexpected error in JSON conversion when writing to stream")
            self.logger.debug("-" * 60)

        except Exception as error:
            if strict:
                raise
            self.logger.debug("-" * 60)
            self.logger.debug("Client disconnected unexpectedly: %s", type(error).__name__)
            self.access.info("Client disconnected unexpectedly")
            self.logger.debug("-" * 60)
            self.logger.debug("-" * 60)
