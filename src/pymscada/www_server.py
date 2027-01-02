"""WWW Server."""
import asyncio
from aiohttp import web, WSMsgType
import logging
from pathlib import Path
from struct import pack, unpack_from
import socket
import time
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagTyped, TagBytes, TagDict, TYPES, \
    new_tag
import pymscada.protocol_constants as pc
from pymscada_html import get_html_file


def standardise_tag_info(tagname: str, tag: dict):
    """Correct tag dictionary in place to be suitable for web client."""
    tag['name'] = tagname
    tag['id'] = None
    if 'desc' not in tag:
        tag['desc'] = tagname
    if 'multi' in tag:
        tag['type'] = 'int'
    else:
        if 'type' not in tag:
            tag['type'] = 'float'
        else:
            if tag['type'] not in TYPES:
                tag['type'] = 'str'
    if tag['type'] == 'int':
        tag['dp'] = 0
    elif tag['type'] == 'float' and 'dp' not in tag:
        tag['dp'] = 2
    elif tag['type'] == 'str' and 'dp' in tag:
        del tag['dp']
    if 'deadband' not in tag:
        tag['deadband'] = None


class Interface():
    """Provide an interface between web client rta and the action."""

    def __init__(self, tagname: str) -> None:
        """Return path tagname for rta requests."""
        self.tag = TagDict(tagname)

    def ask(self, message):
        """Process the message."""
        logging.warning(message)


class WSHandler():
    """
    Websocket handler pushes displays, tags and values to client.

    Maintains a client state insofar as tag updates are concerned.
    This are transitory, lasting for a given web browser client.
    """

    ids = set(range(1, 1000))

    def __init__(self, ws: web.WebSocketResponse, pages: dict,
                 tag_info: dict[str, dict], do_rta, interface: Interface,
                 config: dict, ip: str):
        """Create callbacks to monitor tag values."""
        self.ws = ws
        self.ip = ip
        self.pages = pages
        self.tag_info = tag_info
        self.config = config
        self.tag_by_id: dict[int, TagTyped] = {}
        self.tag_by_name: dict[str, TagTyped] = {}
        self.queue = asyncio.Queue()
        self.do_rta = do_rta
        self.rta_id = self.ids.pop()
        logging.warning(f'websocket id {self.rta_id} connected {self.ip}')
        self.interface = interface

    def __del__(self):
        """Depends on garbage collector. Is OK."""
        self.ids.add(self.rta_id)

    async def send_queue(self):
        """Run forever, write from queue."""
        try:
            while True:
                as_bytes, message = await self.queue.get()
                if as_bytes:
                    # logging.debug(f'{self.rta_id} as bytes {message}')
                    await self.ws.send_bytes(message)
                else:
                    # logging.debug(f'{self.rta_id} as json {message}')
                    await self.ws.send_json(message)
        except asyncio.CancelledError:
            pass
        except ConnectionError as e:
            logging.warning(f'{self.rta_id}: send queue closed {e}')

    def publish(self, tag: TagTyped):
        """
        Prepare message for web client.

        javascript number is IEEE754 64-bit float.
        52-bits fraction where leading 1 is implicit. 2**53 - 1
        This is also the integer, so +/- 9,007,199,254,740,991
        mscada uses microsec, today is   1,692,472,361,000,000
        Today is 20 Aug 2023, 07:12:46.

        Use q, Q and d for time, int and float.
        i.e. Uint64, Int64, Float64.
        """
        if tag.type == int:
            self.queue.put_nowait((True, pack(
                '!HHQq',            # Network big-endian
                tag.id,             # Uint16
                pc.TYPE.INT,        # Uint16
                tag.time_us,        # Uint64
                tag.value           # Int64
            )))
        elif tag.type == float:
            self.queue.put_nowait((True, pack(
                '!HHQd',            # Network big-endian
                tag.id,             # Uint16
                pc.TYPE.FLOAT,      # Uint16
                tag.time_us,        # Uint64
                tag.value           # Float64
            )))
        elif tag.type == str:
            asbytes = tag.value.encode()
            self.queue.put_nowait((True, pack(
                f'!HHQ{len(asbytes)}s',  # Network big-endian
                tag.id,             # Uint16
                pc.TYPE.STR,        # Uint16
                tag.time_us,        # Uint64
                asbytes             # Char as needed
            )))
        elif tag.type is bytes:
            rta_id = unpack_from('>H', tag.value)[0]
            if rta_id in [0, self.rta_id]:
                logging.info(f'{self.rta_id}: {tag.name} bytes matches id')
                self.queue.put_nowait((True, pack(
                    f'!HHQ{len(tag.value)}s',  # Network big-endian
                    tag.id,             # Uint16
                    pc.TYPE.BYTES,      # Uint16
                    tag.time_us,        # Uint64
                    tag.value           # Char as needed
                )))
            else:
                logging.info(f'{self.rta_id}: {tag.name} bytes mismatch id')
        elif tag.type is list:
            self.queue.put_nowait((False, {
                'type': 'tag',
                'payload': {
                    'tagid': tag.id,
                    'time_us': tag.time_us,
                    'value': tag.value
                }
            }))
        elif tag.type is dict:
            if '__rta_id__' in tag.value and tag.value['__rta_id__'] != 0:
                if tag.value['__rta_id__'] != self.rta_id:
                    return
            self.queue.put_nowait((False, {
                'type': 'tag',
                'payload': {
                    'tagid': tag.id,
                    'time_us': tag.time_us,
                    'value': tag.value
                }
            }))

    def notify_id(self, tag: TagTyped):
        """Must be done here."""
        logging.info(f'{self.rta_id}: send id to browser for {tag.name}')
        self.tag_info[tag.name]['id'] = tag.id
        self.tag_by_id[tag.id] = tag
        self.tag_by_name[tag.name] = tag
        self.queue.put_nowait(
            (False, {'type': 'tag_info', 'payload': self.tag_info[tag.name]}))
        tag.add_callback(self.publish)
        tag.del_callback_id(self.notify_id)

    def do_sub(self, tagname: str):
        """Subscribe to tag value."""
        try:
            tag = self.tag_by_name[tagname]
        except KeyError:
            if tagname not in self.tag_info:
                logging.warning(f'{self.rta_id}: no {tagname} in tag_info')
                return
            tagtype = self.tag_info[tagname]['type']
            if tagtype == 'bytes':
                tag = TagBytes(tagname)
            else:
                tag = new_tag(tagname, tagtype)
        if tag.id is None:
            tag.add_callback_id(self.notify_id)
        else:
            self.notify_id(tag)
            if not tag.is_none:
                self.publish(tag)

    async def connection_active(self):
        """Run while the connection is active and don't return."""
        send_queue = asyncio.create_task(self.send_queue())
        self.queue.put_nowait(
            (False, {'type': 'config', 'payload': self.config}))
        self.queue.put_nowait(
            (False, {'type': 'pages', 'payload': self.pages}))
        async for msg in self.ws:
            if msg.type == WSMsgType.TEXT:
                logging.info(f'{self.rta_id}: websocket recv {msg.json()}')
                command = msg.json()
                action = command['type']
                tagname = command['tagname']
                value = command['value']
                time_us = int(time.time() * 1e6)
                bus = None
                if action == 'set':  # pc.CMD_SET
                    logging.warning(f'{self.rta_id}: {self.ip} set '
                                    f'{tagname} {value}')
                    tag = self.tag_by_name.get(tagname)
                    if tag is None:
                        logging.warning(f'{self.rta_id}: set {tagname} '
                                        'rejected, not subscribed')
                    elif type(value) is int and tag.type is float:
                        tag.set_value(float(value), time_us, bus)
                    elif type(value) != tag.type:
                        logging.warning(f'{self.rta_id}: set {tagname} '
                                        f'rejected, not {tag.type.__name__}')
                    else:
                        tag.set_value(value, time_us, bus)
                elif action == 'rta':  # pc.CMD_RTA
                    if 'File' in value:
                        file = await anext(self.ws)
                        value['_file_data'] = file.data
                    value['__rta_id__'] = self.rta_id
                    self.do_rta(tagname, value)
                # elif action == 'request_to_author':
                #     self.interface.ask(command)
                elif action == 'sub':  # pc.CMD_SUB
                    self.do_sub(tagname)
                elif action == 'get':  # pc.CMD_GET
                    logging.warning(f'{self.rta_id}: CMD_GET not implemented.')
                elif action == 'unsub':  # pc.CMD_UNSUB
                    logging.warning(f'{self.rta_id}: CMD_UNSUB not '
                                    'implemented.')
            elif msg.type == WSMsgType.BINARY:
                logging.info(f'{msg.data}')
            elif msg.type == WSMsgType.ERROR:
                logging.warning(f'{self.rta_id}: ws closing error '
                                f'{self.ws.exception()}')
        send_queue.cancel()
        for tag in self.tag_by_id.values():
            tag.del_callback_id(self.notify_id)
            tag.del_callback(self.publish)


class WwwServer:
    """Connect to bus on bus_ip:bus_port, serve on ip:port for webserver."""

    def __init__(self, bus_ip: str = '127.0.0.1', bus_port: int = 1324,
        ip: str = '127.0.0.1', port: int = 8324, get_path: str | None = None,
        tag_info: dict = {}, pages: dict = {}, config: dict = {},
        serve_path: str | None = None, www_tag: str = '__wwwserver__'):
        """
        Connect to bus on bus_ip:bus_port, serve on ip:port for webserver.

        Serves the files at /, as a relative path. The browser uses a
        websocket connection to request and set tag values and subscribe to
        changes.

        Event loop must be running.
        """
        try:
            socket.gethostbyname(bus_ip)
        except socket.gaierror as e:
            raise ValueError(f'Cannot resolve bus IP/hostname: {e}')
        if not isinstance(bus_port, int):
            raise TypeError('bus_port must be an integer')
        if not 1024 <= bus_port <= 65535:
            raise ValueError('bus_port must be between 1024 and 65535')
        try:
            socket.gethostbyname(ip)
        except socket.gaierror as e:
            raise ValueError(f'Cannot resolve IP/hostname: {e}')
        if not isinstance(port, int):
            raise TypeError('port must be an integer')
        if not 1024 <= port <= 65535:
            raise ValueError('port must be between 1024 and 65535')
        if not isinstance(www_tag, str) or not www_tag:
            raise ValueError('www_tag must be a non-empty string')

        self.busclient = BusClient(bus_ip, bus_port, module='WWW Server')
        self.ip = ip
        self.port = port
        self.get_path = get_path
        self.serve_path = Path(serve_path) if serve_path else None
        for tagname, tag in tag_info.items():
            standardise_tag_info(tagname, tag)
        self.tag_info = tag_info
        self.pages = pages
        self.config = config
        self.interface = Interface(www_tag)

    async def redirect_handler(self, _request: web.Request):
        """Point an empty request to the index."""
        if self.get_path is None:
            file = get_html_file('index.html')
        else:
            file = Path(self.get_path, 'index.html')
        return web.FileResponse(file)

    async def web_handler(self, request: web.Request):
        """Point an empty request to the index."""
        logging.info(f"read {request.match_info['file']}")
        name = request.match_info['file']
        if Path(name).name != name:
            return web.HTTPForbidden(reason='outside path not permitted')
        if self.get_path is None:
            file = get_html_file(name)
        else:
            file = Path(self.get_path, name)
        return web.FileResponse(file)

    async def path_handler(self, request: web.Request):
        """Plain files."""
        logging.info(f"path {request.match_info['path']}")
        if self.serve_path is None:
            return web.HTTPForbidden(reason='path not configured')
        # resolve needed to avoid path ../../private.file
        root = self.serve_path.resolve()
        path = root.joinpath(request.match_info['path']).resolve()
        if not path.is_relative_to(root):
            return web.HTTPForbidden(reason='outside path not permitted')
        if path.is_dir():
            return web.HTTPForbidden(reason='folder not permitted')
        if not path.exists():
            return web.HTTPNotFound(reason='no such file in path')
        return web.FileResponse(path)

    async def websocket_handler(self, request: web.Request):
        """Wait for connections. Create a new one each time."""
        peer = request.transport.get_extra_info('peername')
        ip = peer[0]
        if ip in ('127.0.0.1', '::1'):
            forwarded = request.headers.get('X-Forwarded-For')
            if forwarded:
                ip = forwarded.split(',')[-1].strip()  # last is proxy-added
        logging.info(f"WS from {peer} client {ip}")
        ws = web.WebSocketResponse(max_msg_size=0)  # disables max message size
        await ws.prepare(request)
        await WSHandler(ws, self.pages, self.tag_info, self.busclient.rta,
                        self.interface, self.config, ip).connection_active()
        await ws.close()
        logging.info(f"WS closed {peer}")
        return ws

    async def on_prepare(self, request, response):
        """Set the cache headers. Angular builds apps with a hash."""
        if request.path == '/index.html':
            response.headers['Cache-Control'] = 'no-cache'
        else:
            response.headers['Cache-Control'] =\
                'public,max-age=31536000,immutable'

    async def start(self):
        """Provide a web server."""
        await self.busclient.start()
        self.webapp = web.Application()
        routes = [web.get('/', self.redirect_handler),
                  web.get('/ws', self.websocket_handler),
                  web.get('/{file}', self.web_handler),
                  web.get('/{path:.*}', self.path_handler)]
        self.webapp.add_routes(routes)
        self.webapp.on_response_prepare.append(self.on_prepare)
        self.runner = web.AppRunner(self.webapp, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.ip, self.port)
        await self.site.start()
