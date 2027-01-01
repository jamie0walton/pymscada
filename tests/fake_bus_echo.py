"""
Test bus echo client.


Receive a list of tags to allow a set tag to echo back
on a mapped tag.
"""
import asyncio
from functools import partial
import logging
import sys
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagDict, new_tag


def callback(a, b):
    """Copies a tag value from the bus back to another tag."""
    a.value = b.value


def rta_echo(tag: TagDict, request: dict):
    """Publish an RTA request on the tag it was sent to."""
    tag.value = {'__rta_id__': request['__rta_id__'], 'data': request}


async def add(client: BusClient, echo_tag: TagDict, request: dict):
    """Add the requested tags, report when they have IDs."""
    if 'set' in request:
        name, tagtype, value = request['set']
        tags = [new_tag(name, tagtype)]
        tags[0].value = value
    elif 'map' in request:
        src, dest, tagtype = request['map']
        tags = [new_tag(src, tagtype), new_tag(dest, tagtype)]
        tags[0].add_callback(partial(callback, tags[1]))
    elif 'rta' in request:
        tags = [new_tag(request['rta'], 'dict')]
        tags[0].value = {}
        client.add_callback_rta(tags[0].name, partial(rta_echo, tags[0]))
    else:
        logging.error(f'Invalid echo request {request}')
        return
    while any(tag.id is None for tag in tags):
        await asyncio.sleep(0.01)
    echo_tag.value = {'done': request}


def rta_handler(client: BusClient, echo_tag: TagDict):
    """__bus_echo__."""

    def rta(data: dict):
        """Process request set."""
        nonlocal echo_tag
        if 'ping' in data:
            echo_tag.value = {'pong': data['ping']}
        else:
            asyncio.create_task(add(client, echo_tag, data))

    return rta


async def main(port):
    """Set up maps."""
    client = BusClient(port=port, module="Bus Echo")
    await client.start()
    echo_tag = TagDict('__bus_echo__')
    echo_tag.value = {'ready': True}
    client.add_callback_rta(echo_tag.name, rta_handler(client, echo_tag))
    await asyncio.get_event_loop().create_future()

if __name__ == '__main__':
    asyncio.run(main(int(sys.argv[1])))
