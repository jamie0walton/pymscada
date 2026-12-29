import asyncio
import os
import pytest
import time
from pymscada.iodrivers.witsapi import WitsAPIClient
from pymscada.tag import Tag
from tests.test_bus_server import bus_server, client_tags

BUS_ID = 999


@pytest.mark.asyncio
async def test_wits_api(bus_server):
    """Test reading pricing data from WITS API."""
    client_id = os.getenv('MSCADA_WITS_CLIENT_ID')
    client_secret = os.getenv('MSCADA_WITS_CLIENT_SECRET')
    url = os.getenv('MSCADA_WITS_URL')
    if not client_id:
        pytest.skip("MSCADA_WITS_CLIENT_ID environment variable not set")
    if not client_secret:
        pytest.skip("MSCADA_WITS_CLIENT_SECRET environment variable not set")
    if not url:
        pytest.skip("MSCADA_WITS_URL environment variable not set")
    api_config = {
        'url': url,
        'client_id': client_id,
        'client_secret': client_secret,
        'gxp_list': ['MAT1101'],
        'back': 1,
        'forward': 10
    }
    values = []

    def callback(tag: Tag):
        values.append((tag.value, tag.time_us, tag.from_bus))

    tag = Tag('MAT1101', float)
    tag.add_callback(callback, BUS_ID)
    client = WitsAPIClient(bus_port=bus_server, api=api_config)
    try:
        await client.start()
        t0 = int(time.time()* 1000000)
        await client.fetch_data()
        await asyncio.sleep(2)
        assert len(values) > 10, "No values received"
        assert isinstance(values[0][0], float), "First value is not a float"
        assert isinstance(values[0][1], int), "First value has no timestamp"
        assert isinstance(values[0][2], int), "First value has no from_bus"
        future_count = 0
        past_count = 0
        for _, time_us, _ in values:
            if time_us > t0:
                future_count += 1
            else:
                past_count += 1
        assert past_count > 4, "Not enough past values received"
        assert future_count > 4, "Not enough future values received"
    finally:
        client.handle.cancel()
        await client.periodic.stop()
        await client.busclient.shutdown()
        if client.session:
            await client.session.close()
