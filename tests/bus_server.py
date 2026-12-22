"""Run an isolated bus server for tests."""
import asyncio
import json
import sys
from struct import pack
import pymscada.protocol_constants as pc
from pymscada.bus_server import BusTags, BusTag, BusServer


class TestBusServer(BusServer):
    """Bus server with feedback."""

    def __init__(self, port: int):
        """Initialize the server and feedback tag."""
        super().__init__(port=port)
        self.pytest_tag = BusTag(b'__pytest__')
        data = json.dumps({}).encode()
        self.pytest_tag.value = pack(f'!B{len(data)}s', pc.TYPE.JSON, data)
        self.track_tags()

    def track_tags(self):
        """Add the feedback callback to every application bus tag."""
        for tag in BusTags._tag_by_id.values():
            if tag is not self.pytest_tag:
                tag.add_callback(self.tag_changed, 0)

    def tag_changed(self, tag: BusTag, bus_id: int):
        """Publish changed tag state through the feedback tag."""
        state = {tag.name.decode(): {
            'id': tag.id,
            'time': tag.time_us,
            'value': list(tag.value or b''),
        }}
        data = json.dumps(state).encode()
        value = pack(f'!B{len(data)}s', pc.TYPE.JSON, data)
        self.pytest_tag.update(value, tag.time_us, 0)

    def process(self, bus_id, cmd: int, tag_id, time_us, data):
        """Process a message and track tags created while processing it."""
        super().process(bus_id, cmd, tag_id, time_us, data)
        self.track_tags()


async def main(port):
    """Run a test bus server until the process exits."""
    busserver = TestBusServer(port=port)
    server = await busserver.start()
    bound_port = server.sockets[0].getsockname()[1]
    print(bound_port, flush=True)
    try:
        await asyncio.get_running_loop().create_future()
    finally:
        server.close()
        await server.wait_closed()


if __name__ == '__main__':
    asyncio.run(main(int(sys.argv[1])))
