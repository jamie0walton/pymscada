"""Modbus client writes to Modbus server, both connected to a real bus."""
import asyncio
import socket
import time
import pytest
import pytest_asyncio
from pymscada.bus_client_tag import TagFloat, TagInt
from pymscada.bus_server import BusServer
from pymscada.iodrivers.modbus_client import ModbusClient
from pymscada.iodrivers.modbus_server import ModbusServer

BUS_ID = 999


def now_us():
    return int(time.time() * 1e6)


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest_asyncio.fixture
async def bus_port():
    port = free_port()
    server = await BusServer(port=port).start()
    yield port
    server.close()
    await server.wait_closed()


@pytest_asyncio.fixture
async def modbus_server(bus_port):
    server = ModbusServer(
        bus_port=bus_port,
        rtus=[{
            'name': 'RTU',
            'ip': '127.0.0.1',
            'port': free_port(),
            'data': [{'unit': 1, 'file': '4x', 'start': 1, 'end': 28}],
        }],
        tags={
            'server_a_int16': {'type': 'int16', 'data': 'RTU:1:4x:1'},
            'server_a_int32': {'type': 'int32', 'data': 'RTU:1:4x:2'},
            'server_a_int64': {'type': 'int64', 'data': 'RTU:1:4x:4'},
            'server_a_float32': {'type': 'float32', 'data': 'RTU:1:4x:8'},
            'server_a_float64': {'type': 'float64', 'data': 'RTU:1:4x:10'},
            'server_a_bool': {'type': 'bool', 'data': 'RTU:1:4x:14.3'},
            'server_b_int16': {'type': 'int16', 'data': 'RTU:1:4x:15'},
            'server_b_int32': {'type': 'int32', 'data': 'RTU:1:4x:16'},
            'server_b_int64': {'type': 'int64', 'data': 'RTU:1:4x:18'},
            'server_b_float32': {'type': 'float32', 'data': 'RTU:1:4x:22'},
            'server_b_float64': {'type': 'float64', 'data': 'RTU:1:4x:24'},
            'server_b_bool': {'type': 'bool', 'data': 'RTU:1:4x:28.3'},
        })
    await server.start()
    yield server
    for rtu in server.connections:
        rtu.server.close()
        await rtu.server.wait_closed()
    await server.busclient.shutdown()


@pytest_asyncio.fixture
async def modbus_client(bus_port, modbus_server):
    client = ModbusClient(
        bus_port=bus_port,
        rtus=[{
            'name': 'RTU',
            'ip': '127.0.0.1',
            'port': modbus_server.connections[0].port,
            'rate': 0.05,
            'reads': [{'unit': 1, 'file': '4x', 'start': 15, 'end': 28}],
            'writes': [{'unit': 1, 'file': '4x', 'start': 1, 'end': 14}],
        }],
        tags={
            'client_a_int16': {'type': 'int16', 'write': 'RTU:1:4x:1'},
            'client_a_int32': {'type': 'int32', 'write': 'RTU:1:4x:2'},
            'client_a_int64': {'type': 'int64', 'write': 'RTU:1:4x:4'},
            'client_a_float32': {'type': 'float32', 'write': 'RTU:1:4x:8'},
            'client_a_float64': {'type': 'float64', 'write': 'RTU:1:4x:10'},
            'client_a_bool': {'type': 'bool', 'write': 'RTU:1:4x:14.3'},
            'client_b_int16': {'type': 'int16', 'read': 'RTU:1:4x:15'},
            'client_b_int32': {'type': 'int32', 'read': 'RTU:1:4x:16'},
            'client_b_int64': {'type': 'int64', 'read': 'RTU:1:4x:18'},
            'client_b_float32': {'type': 'float32', 'read': 'RTU:1:4x:22'},
            'client_b_float64': {'type': 'float64', 'read': 'RTU:1:4x:24'},
            'client_b_bool': {'type': 'bool', 'read': 'RTU:1:4x:28.3'},
        })
    await client.start()
    yield client
    connection = client.connections[0]
    await connection.periodic.stop()
    connection.transport.close()
    await client.busclient.shutdown()


@pytest.mark.asyncio
async def test_client_write_server_callback_readback(modbus_client):
    client_a_int16 = TagInt('client_a_int16')
    client_a_int32 = TagInt('client_a_int32')
    client_a_int64 = TagInt('client_a_int64')
    client_a_float32 = TagFloat('client_a_float32')
    client_a_float64 = TagFloat('client_a_float64')
    client_a_bool = TagInt('client_a_bool')
    server_a_int16 = TagInt('server_a_int16')
    server_a_int32 = TagInt('server_a_int32')
    server_a_int64 = TagInt('server_a_int64')
    server_a_float32 = TagFloat('server_a_float32')
    server_a_float64 = TagFloat('server_a_float64')
    server_a_bool = TagInt('server_a_bool')
    server_b_int16 = TagInt('server_b_int16')
    server_b_int32 = TagInt('server_b_int32')
    server_b_int64 = TagInt('server_b_int64')
    server_b_float32 = TagFloat('server_b_float32')
    server_b_float64 = TagFloat('server_b_float64')
    server_b_bool = TagInt('server_b_bool')
    client_b_int16 = TagInt('client_b_int16')
    client_b_int32 = TagInt('client_b_int32')
    client_b_int64 = TagInt('client_b_int64')
    client_b_float32 = TagFloat('client_b_float32')
    client_b_float64 = TagFloat('client_b_float64')
    client_b_bool = TagInt('client_b_bool')
    expected = {
        'client_b_int16': 2,
        'client_b_int32': 70001,
        'client_b_int64': 2**40 + 1,
        'client_b_float32': 2.5,
        'client_b_float64': 1235.5,
        'client_b_bool': 1,
    }
    received = {}
    done = asyncio.Event()

    def client_b_changed(tag):
        received[tag.name] = tag.value
        if received == expected:
            done.set()

    server_a_int16.add_callback(lambda tag: server_b_int16.set_value(
        tag.value + 1, now_us(), BUS_ID), BUS_ID)
    server_a_int32.add_callback(lambda tag: server_b_int32.set_value(
        tag.value + 1, now_us(), BUS_ID), BUS_ID)
    server_a_int64.add_callback(lambda tag: server_b_int64.set_value(
        tag.value + 1, now_us(), BUS_ID), BUS_ID)
    server_a_float32.add_callback(lambda tag: server_b_float32.set_value(
        tag.value + 1, now_us(), BUS_ID), BUS_ID)
    server_a_float64.add_callback(lambda tag: server_b_float64.set_value(
        tag.value + 1, now_us(), BUS_ID), BUS_ID)
    server_a_bool.add_callback(lambda tag: server_b_bool.set_value(
        tag.value, now_us(), BUS_ID), BUS_ID)
    client_b_int16.add_callback(client_b_changed, BUS_ID)
    client_b_int32.add_callback(client_b_changed, BUS_ID)
    client_b_int64.add_callback(client_b_changed, BUS_ID)
    client_b_float32.add_callback(client_b_changed, BUS_ID)
    client_b_float64.add_callback(client_b_changed, BUS_ID)
    client_b_bool.add_callback(client_b_changed, BUS_ID)
    async with asyncio.timeout(5):
        while client_b_int16.is_none:
            await asyncio.sleep(0.05)
        client_a_int16.set_value(1, now_us(), BUS_ID)
        client_a_int32.set_value(70000, now_us(), BUS_ID)
        client_a_int64.set_value(2**40, now_us(), BUS_ID)
        client_a_float32.set_value(1.5, now_us(), BUS_ID)
        client_a_float64.set_value(1234.5, now_us(), BUS_ID)
        client_a_bool.set_value(1, now_us(), BUS_ID)
        await done.wait()
    assert server_a_int16.value == 1
    assert server_a_int32.value == 70000
    assert server_a_int64.value == 2**40
    assert server_a_float32.value == 1.5
    assert server_a_float64.value == 1234.5
    assert server_a_bool.value == 1
