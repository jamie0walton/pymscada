"""Network-free Modbus client tests."""
from struct import pack
import pytest
from pymscada.bus_client import BusClient
from pymscada.bus_client_tag import TagTyped
from pymscada.iodrivers.modbus_client import (
    ModbusClientConnector,
    Tags,
)


BUS_ID = 999


@pytest.fixture
def busclient():
    client = BusClient(ip=None, port=None, module='test_modbusclient')
    yield client
    TagTyped.del_bus_callback()


def test_client_tags_map_addresses_and_sizes(busclient):
    tags = Tags({
        'client_int16': {'type': 'int16', 'read': 'RTU:1:4x:1'},
        'client_int32': {'type': 'int32', 'read': 'RTU:1:4x:3'},
        'client_float32': {
            'type': 'float32',
            'write': 'RTU:1:4x:7'
        },
        'client_bool': {'type': 'bool', 'read': 'RTU:1:4x:9.2'},
    })
    assert tags.reads['client_int16'].byte == 0
    assert tags.reads['client_int32'].size == 2
    assert tags.writes['client_float32'].byte == 12
    assert tags.writes['client_float32'].size == 2
    assert tags.read_map['RTU:1:4x:3'] == ['client_int32']
    assert tags.read_map['RTU:1:4x:4'] == ['client_int32']


def test_client_update_read_tags_from_table(busclient):
    tags = Tags({
        'client_int16_value': {
            'type': 'int16',
            'read': 'RTU:1:4x:1'
        },
        'client_bool_value': {
            'type': 'bool',
            'read': 'RTU:1:4x:2.3'
        },
        'client_float32_value': {
            'type': 'float32',
            'read': 'RTU:1:4x:3'
        },
    })
    float_packed = pack('>f', 3.25)
    data = {
        'RTU:1:4x': bytearray(
            pack('>h', -42) + pack('>H', 1 << 3)
            + float_packed[2:4] + float_packed[0:2]
        )
    }
    connector = ModbusClientConnector(
        name='RTU', ip='127.0.0.1', port=502, rate=1.0,
        reads=[{'unit': 1, 'file': '4x', 'start': 1, 'end': 4}],
        writes=[], tags=tags)
    connector.data = data
    time_us = 123456
    connector.update_tag_value('RTU:1:4x', 'client_int16_value', time_us)
    connector.update_tag_value('RTU:1:4x', 'client_bool_value', time_us)
    connector.update_tag_value('RTU:1:4x', 'client_float32_value', time_us)
    assert tags.reads['client_int16_value'].tag.value == -42
    assert tags.reads['client_bool_value'].tag.value == 1
    assert tags.reads['client_float32_value'].tag.value == 3.25


def test_client_write_tag_updates_table(busclient):
    tags = Tags({
        'client_int16_write': {
            'type': 'int16',
            'write': 'RTU:1:4x:1'
        },
        'client_float32_write': {
            'type': 'float32',
            'write': 'RTU:1:4x:3'
        },
        'client_bool_write': {
            'type': 'bool',
            'write': 'RTU:1:4x:5.2'
        },
    })
    connector = ModbusClientConnector(
        name='RTU', ip='127.0.0.1', port=502, rate=1.0,
        reads=[], writes=[{'unit': 1, 'file': '4x', 'start': 1, 'end': 5}],
        tags=tags)
    time_us = 123456
    tags.writes['client_int16_write'].tag.set_value(-42, time_us, BUS_ID)
    tags.writes['client_float32_write'].tag.set_value(3.25, time_us, BUS_ID)
    tags.writes['client_bool_write'].tag.set_value(1, time_us, BUS_ID)
    data = connector.data['RTU:1:4x']
    assert data[0:2] == pack('>h', -42)
    assert data[4:8] == pack('>f', 3.25)[2:4] + pack('>f', 3.25)[0:2]
    assert data[8:10] == pack('>H', 1 << 2)
