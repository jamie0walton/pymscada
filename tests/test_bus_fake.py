"""Prove the bus test fixture works"""
import json
import pytest
from pymscada.protocol_constants import COMMAND, TYPE


def decode_json(value):
    """Unpack a JSON tag value."""
    assert value[0] == TYPE.JSON, value
    return json.loads(value[1:])


@pytest.mark.asyncio
async def test_connect(connect):
    """For testing COMMAND.SET is fed back through __pytest__."""
    bus_client = await connect()
    bus_id = await bus_client.get_id(b'__pytest__')
    bus_client.write(COMMAND.SUB, bus_id, b'')
    assert await bus_client.expects(bus_id, {'state': 'started'})
    # test bus server is ready, test with a tag
    tag_id = await bus_client.get_id(b'a_tag')
    bus_client.write(COMMAND.SET, tag_id, b'xy', 123)
    assert await bus_client.expects(bus_id, {'a_tag': {
        'id': tag_id, 'value': list(b'xy')}})
