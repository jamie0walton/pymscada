"""Test Alarms."""
from pathlib import Path
import pytest
import pytest_asyncio
import time
from pymscada.alarms import Alarms, ALM, INF, split_operator, \
    standardise_tag_info
from pymscada.bus_client_tag import TagFloat, TagDict
from tests.test_bus_server import bus_server, client_tags


def test_split_operator():
    assert split_operator('> 2') == {
        'operator': '>',
        'value': 2.0,
        'for': 0
    }
    assert split_operator('>= 2.0') == {
        'operator': '>=',
        'value': 2.0,
        'for': 0
    }
    assert split_operator('> 500 for 30') == {
        'operator': '>',
        'value': 500.0,
        'for': 30
    }
    try:
        split_operator('>100for60')
    except ValueError:
        assert True
    else:
        assert False


def test_standardise_tag_info():
    tag = {'name': 'TEST_TAG', 'units': 'ms', 'alarm': '> 2'}
    standardise_tag_info('TEST_TAG', tag)
    assert tag['name'] == 'TEST_TAG'
    assert tag['desc'] == 'TEST_TAG'
    assert tag['units'] == 'ms'
    assert tag['alarm'] == ['> 2']
    assert tag['type'] == float
    assert tag['dp'] == 2
    assert tag['id'] is None


@pytest_asyncio.fixture
async def start_alarms(bus_server):
    """Create a fixture for DB access."""
    tag_info = {
        'localhost_ping': {
            'desc': 'Ping time to localhost',
            'units': 'ms',
            'dp': 1,
            'alarm': '> 2',
            'type': 'float',
        },
        'Murupara_Temp': {
            'desc': 'Murupara Temp',
            'units': 'C',
            'dp': 1,
            'alarm': '> 2 for 30',
        }
    }
    BUS_ID = 900
    values: list[dict] = []

    def cb(tag):
        values.append(tag.value)

    db_path = Path('tests/test_assets/alarms.sqlite')
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)
    alarms = Alarms(bus_port=bus_server, db=str(db_path), tag_info=tag_info)
    alarm_tag = TagDict('__alarms__')
    alarm_tag.add_callback(cb, BUS_ID)
    www_tag = TagDict('__wwwserver__')
    await alarms.start()
    yield alarms, alarm_tag, www_tag, values
    await alarms.periodic.stop()
    await alarms.busclient.shutdown()
    alarms.connection.close()


@pytest.mark.asyncio
async def test_db_and_tag(start_alarms):
    """Basic test of the __alarms__ tag, start and first value."""
    alarms, tag, www_tag, values = start_alarms
    assert tag.value['id'] == 1  # Start record
    assert tag.value['kind'] == INF  # INF
    assert 'Alarm logging started' in tag.value['desc']
    record = {
        'action': 'ADD',
        'alarm_string': 'TEST_TAG > 2',
        'date_ms': 1234567890123,
        'kind': ALM,
        'desc': 'Test alarm condition',
        'group': 'TEST'
    }
    alarms.rta_cb(record)
    assert tag.value['id'] == 2  # First value, second record
    assert tag.value['kind'] == ALM
    assert tag.value['desc'] == 'Test alarm condition'


def test_history_queries(start_alarms):
    """Write 10 alarms and read back the most recent."""
    alarms, tag, www_tag, values = start_alarms
    BUS_ID = 901
    record = {
        'action': 'ADD',
        'alarm_string': 'Alarm string',
        'date_ms': 12345,
        'kind': ALM,
        'desc': 'Test alarm',
        'group': 'TEST'
    }
    for i in range(10):
        record['date_ms'] -= 1
        alarms.rta_cb(record)
    rq = {
        '__rta_id__': BUS_ID,
        'action': 'HISTORY',
        'date_ms': 12345 - 5.1, # very old time.
        'reply_tag': '__wwwserver__'
    }
    alarms.rta_cb(rq)
    values = [v for v in values if v['__rta_id__'] == BUS_ID]
    assert all(value['date_ms'] > rq['date_ms'] for value in values)


def test_alarm_tag(start_alarms):
    """Test request to author of alarm history."""
    alarms, tag, www_tag, values = start_alarms
    BUS_ID = 902
    tag_name = 'localhost_ping'
    ping_tag = TagFloat(tag_name)
    ping_tag.set_value(3.0, 12345000, BUS_ID)
    rq = {
        '__rta_id__': BUS_ID,
        'action': 'HISTORY',
        'date_ms': 10000,
        'reply_tag': '__wwwserver__'
    }
    alarms.rta_cb(rq)
    broadcast_values = [v for v in values if v.get('__rta_id__') == 0]
    values = [v for v in values if v.get('__rta_id__') == BUS_ID]
    assert any(v['alarm_string'] == 'localhost_ping > 2' and
               v['desc'] == 'Ping time to localhost 3.0 ms' and
               v['date_ms'] == 12345 and v['kind'] == ALM
               for v in broadcast_values)
    assert any(v['alarm_string'] == 'localhost_ping > 2' and
               v['desc'] == 'Ping time to localhost 3.0 ms' and
               v['date_ms'] == 12345 and v['kind'] == ALM
               for v in values)


def test_delay_alarm(start_alarms):
    """Test only alarms when alarm has been present for required duration."""
    BUS_ID = 903
    alarms, tag, www_tag, values = start_alarms
    tag_name = 'Murupara_Temp'
    time_us = int(time.time() * 1000000)
    temp_tag = TagFloat(tag_name)
    temp_tag.set_value(50.0, time_us - 60000000, BUS_ID)
    temp_tag.set_value(0.0, time_us - 1000000, BUS_ID)
    temp_tag.set_value(200.0, time_us, BUS_ID)
    rq = {
        '__rta_id__': BUS_ID,
        'action': 'HISTORY',
        'date_ms': 10000,
        'reply_tag': '__wwwserver__'
    }
    alarms.rta_cb(rq)
    values = [v for v in values if v.get('__rta_id__') == BUS_ID]
    assert any(v['desc'] == 'Alarm logging started' for v in values)
    assert any(v['desc'] == 'Murupara Temp 50.0 C' for v in values)
