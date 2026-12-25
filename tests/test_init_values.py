"""Tests for initvalues module."""

import logging
import pytest
import pytest_asyncio
from pymscada.bus_client import BusClient
from pymscada.init_values import InitValuesBus, InitValuesLogic, Tags
from tests.test_bus_server import bus_server, client_tags


@pytest_asyncio.fixture
async def busclient(bus_server):
    """Connect a bus client so TagTyped can be instantiated."""
    client = BusClient(port=bus_server, module='test_initvalues')
    await client.start()
    yield client
    await client.shutdown()


@pytest.mark.asyncio
async def test_tags_apply_init_to_none(busclient, caplog):
    tag_info = {
        'iv_none_1': {'type': 'str', 'init': 'hello'},
    }
    tags = Tags(tag_info)
    logic = InitValuesLogic(tags)
    with caplog.at_level(logging.INFO):
        logic.apply_init_values()
    # A tag with no value takes its init value.
    assert tags.tags['iv_none_1'].value == 'hello'
    assert 'iv_none_1 initialised' in caplog.text


@pytest.mark.asyncio
async def test_tags_preserve_valid_non_none(busclient, caplog):
    tag_info = {
        'iv_keep_1': {'type': 'str', 'init': 'fallback'},
    }
    tags = Tags(tag_info)
    tags.tags['iv_keep_1'].set_value('bus-value', 1, 0)
    logic = InitValuesLogic(tags)
    with caplog.at_level(logging.INFO):
        logic.apply_init_values()
    # An existing value is not overwritten by the init value.
    assert tags.tags['iv_keep_1'].value == 'bus-value'
    assert 'already bus-value' in caplog.text


def test_tags_skip_init_type_mismatch(caplog):
    tag_info = {
        'iv_fix_1': {'type': 'float', 'init': 'what'},
    }
    with caplog.at_level(logging.INFO):
        tags = Tags(tag_info)
    # An init value of the wrong type is rejected with a warning.
    assert 'iv_fix_1' not in tags.tags
    assert 'iv_fix_1' not in tags.init
    assert 'iv_fix_1 init value type is' in caplog.text


@pytest.mark.asyncio
async def test_initvalues_start_runs_init(bus_server):
    module = InitValuesBus(
        bus_ip='127.0.0.1',
        bus_port=bus_server,
        tag_info={'iv_start_1': {'type': 'int', 'init': 5}},
    )
    await module.start()
    # Starting the module applies init values.
    assert module.tags.tags.tags['iv_start_1'].value == 5
    await module.busclient.shutdown()
