"""Test Math class."""
import pytest
import pytest_asyncio
from pymscada.bus_client_tag import TagFloat
from pymscada.math import Math
from tests.test_bus_server import bus_server, client_tags

BUS_ID = 999


@pytest_asyncio.fixture
async def start_math(bus_server):
    """Start a Math module with one sum, connected as in production."""
    modules = []

    async def start(name: str, tagnames: list[str]):
        config = {name: {'action': 'sum', 'tagnames': tagnames,
                         'deadband': 0.0}}
        math = Math(bus_port=bus_server, config=config)
        modules.append(math)
        await math.start()
        return math.runner.actions[name]

    yield start
    for math in modules:
        await math.runner.periodic.stop()
        await math.busclient.shutdown()


@pytest.mark.asyncio
async def test_math_element_create(start_math):
    """Test MathElement creation."""
    element = await start_math(
        'create_Sum_Gen', ['create_G1_MW', 'create_G2_MW'])
    assert element.dst_tag.name == 'create_Sum_Gen'
    assert len(element.sum_tags) == 2


@pytest.mark.asyncio
async def test_math_element_calc(start_math):
    """Test math element calculations."""
    element = await start_math(
        'calc_Sum_Gen', ['calc_G1_MW', 'calc_G2_MW'])
    TagFloat('calc_G1_MW').set_value(5.0, 0, BUS_ID)
    assert element.dst_tag.is_none
    TagFloat('calc_G2_MW').set_value(7.0, 0, BUS_ID)
    assert element.dst_tag.value == pytest.approx(12.0)


@pytest.mark.asyncio
async def test_math_element_multiple_inputs(start_math):
    """Test math element with multiple inputs."""
    flows = {
        'barrage_RadialGate_1_flow': 10.0,
        'barrage_RadialGate_2_flow': 20.0,
        'barrage_FlapGate_1_flow': 5.0,
        'barrage_FlapGate_2_flow': 15.0,
        'barrage_FlapGate_3_flow': 25.0
    }
    element = await start_math('barrage_flow', list(flows))
    assert len(element.sum_tags) == 5
    for tagname, flow in flows.items():
        TagFloat(tagname).set_value(flow, 0, BUS_ID)
    assert element.dst_tag.value == pytest.approx(75.0)
