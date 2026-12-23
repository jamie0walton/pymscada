"""Connect to the test bus server and echo values."""
import asyncio
from functools import partial
import sys
from pymscada.bus_client import BusClient
from pymscada.tag import Tag, TYPES


def callback(a: Tag, b: Tag):
    """Map values from tag to tag."""
    a.value = b.value


async def add(echo: Tag, request: dict):
    """Add the requested tags, report when they have IDs."""
    if 'set' in request:
        name, tagtype, value = request['set']
        tags = [Tag(name, TYPES[tagtype])]
        tags[0].value = value
    else:
        source, destination, tagtype = request['map']
        tags = [Tag(source, TYPES[tagtype]),
                Tag(destination, TYPES[tagtype])]
        tags[0].add_callback(partial(callback, tags[1]))
    while any(tag.id is None for tag in tags):
        await asyncio.sleep(0.01)
    echo.value = {'done': request}


def rta_handler(tag: Tag):
    """__bus_echo__."""

    def rta(data: dict):
        """Process request set."""
        nonlocal tag
        if 'ping' in data:
            tag.value = {'pong': data['ping']}
        else:
            asyncio.create_task(add(tag, data))

    return rta


async def main(port):
    """Set up maps."""
    client = BusClient(port=port, module="Bus Echo")
    await client.start()
    tag = Tag('__bus_echo__', dict)
    tag.value = {'ready': True}
#    client = BusClient(port=port, module="Bus Echo")
    client.add_callback_rta(tag.name, rta_handler(tag))
#    await client.start()
    await asyncio.get_event_loop().create_future()

if __name__ == '__main__':
    asyncio.run(main(int(sys.argv[1])))
