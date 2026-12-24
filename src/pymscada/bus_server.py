"""Bus protocol pack and unpack."""
import asyncio
from struct import pack, unpack
import time
import logging
import socket
import pymscada.protocol_constants as pc

PROTOCOL_VERSION = 1


class BusTags(type):
    """Enforce unique name and ID."""

    _tag_by_name: dict[bytes, 'BusTag'] = {}
    _tag_by_id: dict[int, 'BusTag'] = {}
    _next_id = 1  # start at 1 so 0 is not a valid ID

    def __call__(cls, tagname: bytes):
        """Return existing tag if tagname already exists."""
        if tagname in cls._tag_by_name:
            return cls._tag_by_name[tagname]
        tag: 'BusTag' = super().__call__(tagname)
        tag.id = cls._next_id
        cls._next_id += 1
        cls._tag_by_name[tagname] = tag
        cls._tag_by_id[tag.id] = tag
        logging.warning(f'assigned {tag.id} to {tagname}')
        return tag


class BusTag(metaclass=BusTags):
    """Bus tag does not use types, depends on app for unique name and id."""

    __slots__ = ('name', 'id', 'value', 'time_us', 'from_bus', 'pub')

    def __init__(self, name: bytes):
        """Name and id must be unique."""
        self.name = name
        self.id = 0
        self.time_us: int = 0
        self.value: bytes = b''
        self.from_bus: int = 0
        self.pub = []

    def add_callback(self, callback, bus_id):
        """Add a callback to update the value when a change is seen."""
        if (callback, bus_id) not in self.pub:
            self.pub.append((callback, bus_id))

    def del_callback(self, callback, bus_id):
        """Remove the callback."""
        if (callback, bus_id) in self.pub:
            self.pub.remove((callback, bus_id))

    def update(self, data: bytes, time_us: int, from_bus: int):
        """Assign value and update subscribers."""
        self.value = data
        self.time_us = time_us
        self.from_bus = from_bus
        for callback, bus_id in self.pub:
            callback(self, bus_id)


class BusConnection():
    """Client bus connection."""

    __slots__ = ('read_callback', 'reader', 'writer', 'read_task', 'addr',
                 'pending')

    def __init__(self, read_callback, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter):
        """Initialise with stream reader and writer."""
        self.read_callback = read_callback
        self.reader = reader
        self.writer = writer
        self.read_task = asyncio.create_task(self.read())
        self.addr = writer.get_extra_info('peername')
        self.pending = {}
        logging.warning(f'{self.addr} connected.')

    def delete(self):
        """Something in here is necessary, just delete all."""
        del self.read_callback
        del self.reader
        del self.writer
        del self.read_task
        del self.addr
        del self.pending

    def write(self, command: pc.COMMAND, tag_id: int, time_us: int,
              data: bytes):
        """Write a message."""
        if self.writer.is_closing():
            if not self.read_task.done():
                self.read_task.cancel()
            return
        if data is None:
            data = b''
        for i in range(0, len(data) + 1, pc.MAX_LEN):
            snip = data[i:i+pc.MAX_LEN]
            size = len(snip)
            msg = pack(f"!BBHHQ{size}s", PROTOCOL_VERSION, command, tag_id,
                       size, time_us, snip)
            self.writer.write(msg)

    async def read(self):
        """Read forever."""
        bus_id = id(self)
        while True:
            # start with the command packet, _always_ 14 bytes
            try:
                head = await self.reader.readexactly(14)
            except (ConnectionResetError, asyncio.IncompleteReadError,
                    asyncio.CancelledError) as e:
                logging.warning(f'{self.addr} read error: {e}')
                break
            version, cmd, tag_id, size, time_us = unpack('!BBHHQ', head)
            if version != PROTOCOL_VERSION:
                logging.critical(f'bad version or misaligned {head.decode()}')
                raise SystemExit('Protocol Error')
            # if the command packet indicates data, get that too
            if size == 0 and tag_id not in self.pending:
                self.read_callback((bus_id, cmd, tag_id, time_us, None))
                continue
            try:
                payload = await self.reader.readexactly(size)
            except (ConnectionResetError, asyncio.IncompleteReadError,
                    asyncio.CancelledError) as e:
                logging.warning(f'{self.addr} read payload error: {e}')
                break
            data = unpack(f'!{size}s', payload)[0]
            # if MAX_LEN then a continuation packet is required
            if size == pc.MAX_LEN:
                try:
                    self.pending[tag_id] += data
                except KeyError:
                    self.pending[tag_id] = data
                continue
            # if not MAX_LEN then this is the final or only packet
            if tag_id in self.pending:
                data = self.pending[tag_id] + data
                del self.pending[tag_id]
            self.read_callback((bus_id, cmd, tag_id, time_us, data))
        # on broken connection
        self.read_callback((bus_id, None, 0, 0, None))


class BusServer:
    """Serve Tags on ip:port, echoing changes to any subscribers."""

    __slots__ = ('ip', 'port', 'server', 'connections', 'bus_tag')

    def __init__(
        self,
        ip: str = '127.0.0.1',
        port: int = 1324,
        bus_tag: str = '__bus__'
    ) -> None:
        """
        Serve Tags on ip:port, echoing changes to any subscribers.

        Each connection can publish and subscribe to tags. Any tag set is
        broadcast to any listeners excepting the connection that sets the
        tag value.

        Event loop must be running.
        """
        try:
            socket.gethostbyname(ip)
        except socket.gaierror as e:
            raise ValueError(f'Cannot resolve IP/hostname: {e}')
        if not isinstance(bus_tag, str):
            raise ValueError('bus_tag must be a string')

        self.ip = ip
        self.port = port
        self.server = None
        self.connections: dict[int, BusConnection] = {}
        self.bus_tag = BusTag(bus_tag.encode())
        self.bus_tag.value = b'\x03started'  # \x03 is string type
        self.bus_tag.time_us = int(time.time() * 1e6)
        self.bus_tag.from_bus = 0

    def publish(self, tag: BusTag, bus_id):
        """Update subcribers with tag value change."""
        if tag.from_bus == bus_id:
            return
        try:
            self.connections[bus_id].write(pc.COMMAND.SET, tag.id, tag.time_us,
                                           tag.value)
        except KeyError:
            tag.del_callback(self.publish, bus_id)

    def process(self, bus_id, cmd: int, tag_id, time_us, data):
        """Process bus message, updating the local tag value."""
        logging.info(f'write {pc.COMMAND.text(cmd)} {tag_id} '
                     f'{"None" if data is None else data[:20]}')
        if cmd == pc.COMMAND.SET:
            try:
                tag = BusTags._tag_by_id[tag_id]
                tag.update(data, time_us, bus_id)
            except KeyError:
                self.connections[bus_id].write(
                    pc.COMMAND.ERR, tag_id, time_us,
                    f"SET KeyError {tag_id}".encode())
        elif cmd == pc.COMMAND.RTA:
            try:
                tag = BusTags._tag_by_id[tag_id]
            except KeyError:
                logging.warning(f'RTA KeyError {tag_id}')
                self.connections[bus_id].write(
                    pc.COMMAND.ERR, tag_id, time_us,
                    f"RTA KeyError {tag_id}".encode())
                return
            try:
                logging.info(f'RTA forwarding {tag.name} rta_bus={tag.from_bus} '
                            f'bus_id={bus_id}')
                self.connections[tag.from_bus].write(
                    pc.COMMAND.RTA, tag_id, tag.time_us, data)
            except KeyError:
                logging.warning(f'RTA forwarding failed: busclient for '
                              f'{tag.name} (from_bus={tag.from_bus}) is gone')
            except Exception as e:
                logging.warning(f'RTA forwarding error {tag.name}: {e}')
                self.connections[bus_id].write(
                    pc.COMMAND.ERR, tag_id, time_us,
                    f"RTA {tag_id} {e}".encode())
            """Reply comes from another BusClient, not the Server."""
        elif cmd == pc.COMMAND.SUB:
            try:
                tag = BusTags._tag_by_id[tag_id]
            except KeyError:
                self.connections[bus_id].write(
                    pc.COMMAND.ERR, tag_id, time_us,
                    f"SUBscribe KeyError {tag_id}".encode())
                return
            self.connections[bus_id].write(pc.COMMAND.SET, tag_id, tag.time_us,
                                           tag.value)
            tag.add_callback(self.publish, bus_id)
        elif cmd == pc.COMMAND.ID:
            try:
                tag = BusTags._tag_by_name[data]
            except KeyError:
                self.connections[bus_id].write(
                    pc.COMMAND.ERR, tag_id, time_us,
                    f"ID {data} undefined".encode())
                tag = BusTag(data)
            self.connections[bus_id].write(pc.COMMAND.ID, tag.id, tag.time_us,
                                           tag.name)
        elif cmd == pc.COMMAND.GET:
            try:
                tag = BusTags._tag_by_id[tag_id]
            except KeyError:
                self.connections[bus_id].write(
                    pc.COMMAND.ERR, tag_id, time_us,
                    f"GET KeyError for {tag_id}".encode())
                return
            self.connections[bus_id].write(pc.COMMAND.SET, tag.id, tag.time_us,
                                           tag.value)
        elif cmd == pc.COMMAND.UNSUB:
            try:
                tag = BusTags._tag_by_id[tag_id]
            except KeyError:
                self.connections[bus_id].write(
                    pc.COMMAND.ERR, tag_id, time_us,
                    f"UNSubscribe KeyError for {tag_id}".encode())
                return
            tag.del_callback(self.publish, bus_id)
        elif cmd == pc.COMMAND.LIST:
            tagname_list = []
            if len(data) == 0:
                for _, tag in BusTags._tag_by_id.items():
                    if tag.time_us > time_us:
                        tagname_list.append(tag.name)
            elif data.startswith(b'^'):
                start = data[1:]
                for _, tag in BusTags._tag_by_id.items():
                    if tag.name.startswith(start):
                        tagname_list.append(tag.name)
            elif data.endswith(b'$'):
                end = data[:-1]
                for _x, tag in BusTags._tag_by_id.items():
                    if tag.name.endswith(end):
                        tagname_list.append(tag.name)
            else:
                for _, tag in BusTags._tag_by_id.items():
                    if data in tag.name:
                        tagname_list.append(tag.name)
            self.connections[bus_id].write(
                pc.COMMAND.LIST, 0, time_us, b' '.join(tagname_list))
        elif cmd == pc.COMMAND.LOG:
            if len(data) > 300:
                logging.warning(f'process: log message too long from {bus_id}')
            else:
                log_msg = data.decode()
                logging.warning(log_msg)
                client_addr = self.connections[bus_id].addr
                self.bus_tag.value = f'\x03{client_addr}: {log_msg}'.encode()
                self.bus_tag.time_us = int(time.time() * 1e6)
        else:  # consider disconnecting
            logging.warning(f'invalid message {cmd}')

    def read_callback(self, command):
        """Process read messages, delete broken connections."""
        bus_id, cmd, tag_id, time_us, data = command
        logging.info(f'recv cmd={cmd} tag_id={tag_id} bus_id={bus_id} '
                     f'size={(0 if data is None else len(data))}')
        if cmd is None:
            # Clean up tag subscriptions before deleting it
            for tag in BusTags._tag_by_id.values():
                tag.del_callback(self.publish, bus_id)
            self.connections[bus_id].delete()
            del self.connections[bus_id]
            return
        self.process(bus_id, cmd, tag_id, time_us, data)

    def new_connection(self, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter):
        """Accept new connections."""
        busconnection = BusConnection(self.read_callback, reader, writer)
        self.connections[id(busconnection)] = busconnection

    async def start(self):
        """Provide a bus server."""
        self.server = await asyncio.start_server(self.new_connection,
                                                 self.ip, self.port)
        addrs = [str(sock.getsockname()) for sock in self.server.sockets]
        logging.info(f'Serving on {", ".join(addrs)}')
        asyncio.create_task(self.server.serve_forever())
        return self.server
