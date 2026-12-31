"""WWW server tests."""
import pytest
import pytest_asyncio
from pymscada.www_server import WwwServer, WSHandler


@pytest_asyncio.fixture
async def www_server(bus_server):
    server = None

    async def start():
        server = WwwServer()