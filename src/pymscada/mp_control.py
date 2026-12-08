import asyncio
import logging
import shutil
import time
from array import array
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from struct import unpack
from yaml import UnsafeLoader, dump, load
from pymscada import BusClient, TagTyped
from pymscada.graph import Graph
from pymscada.milp.model_hyd import HydraulicModel, TimeSeries, Constraint
from pymscada.bus_client_tag import TagInt, TagFloat, TagStr, TagDict, TagBytes
from pymscada.periodic import Periodic
from pymscada.misc import bid_period
from pymscada.bus_misc import BusTask
from pymscada.www_server import standardise_tag_info


OFF = 0
TIMED_RUN = 1
RUNNING = 2
RUN_NOW = 3

# OFF = 0 also needed
FIXED = 1
FREE = 2

YET_TO_RUN = 0
GOOD = 1
BAD = 2

# OFF = 0 also needed
CAPTURE_LAST = 1
CONTINUOUS = 2
WIPE = 3


def find_matching_key_values(key: str, tree):
    """The key and value where the key is a substring."""
    if isinstance(tree, dict):
        for i in tree:
            if key in i:
                yield tree[i]
            yield from find_matching_key_values(key, tree[i])
    elif isinstance(tree, list):
        for i in tree:
            yield from find_matching_key_values(key, i)


class MPCTag:
    def __init__(self, tagname: str, type: str, age_s: int | None = None,
                 deadband: float | None = None):
        self.name = tagname
        self.age_us: int | None = age_s * 1000000 if age_s else None
        if type == 'float':
            self.tag = TagFloat(tagname)
            if self.age_us is not None:
                self.tag.age_us = self.age_us
        elif type == 'int':
            self.tag = TagInt(tagname)
        elif type == 'dict':
            self.tag = TagDict(tagname)
        else:
            raise ValueError(f"Invalid type: {type}")
        self.deadband: float | None = deadband
        self._timeseries: TimeSeries | None = None

    @property
    def value(self) -> float | int | dict:
        """Get the value of the tag."""
        if isinstance(self.tag, TagFloat):
            return self.tag.value
        elif isinstance(self.tag, TagInt):
            return self.tag.value
        elif isinstance(self.tag, TagDict):
            v = self.tag.value
            return {
                'period': [bid_period(x) for x in v['times']],
                'times': v['times'],
                'values': v['values'],
                'setpoint': [x for x in v['values']],
            }
        else:
            raise ValueError(f"Invalid type: {type(self.tag)}")

    @property
    def id(self):
        """Get the id of the tag."""
        if self.tag is None:
            raise ValueError(f"{self.name} Tag is not set.")
        return self.tag.id

    @property
    def times_us(self):
        """Get the times_us of the tag."""
        if isinstance(self.tag, TagFloat):
            return self.tag.times_us
        else:
            raise ValueError(f"Invalid type: {type(self.tag)}")

    @times_us.setter
    def times_us(self, times_us: array[int]):
        """Set the times_us of the tag."""
        if isinstance(self.tag, TagFloat):
            self.tag.times_us = times_us
        else:
            raise ValueError(f"Invalid type: {type(self.tag)}")

    @property
    def values(self):
        """Get the values of the tag."""
        if isinstance(self.tag, TagFloat):
            return self.tag.values
        else:
            raise ValueError(f"Invalid type: {type(self.tag)}")

    @values.setter
    def values(self, values: array[float]):
        """Set the values of the tag."""
        if isinstance(self.tag, TagFloat):
            self.tag.values = values
        else:
            raise ValueError(f"Invalid type: {type(self.tag)}")

    @property
    def timeseries(self):
        """Get the timeseries of the tag."""
        if not isinstance(self.tag, TagFloat):
            raise ValueError(f"Invalid type: {type(self.tag)}")
        if self.age_us is None:
            tsv = self.value
        else:
            last_v = None
            tsv = {}
            for t, v in zip(self.times_us, self.values):
                t = int(t / 1e6)
                if v != last_v:
                    tsv[t] = v
                    last_v = v
            t = int(self.tag.time_us / 1e6)
            if t not in tsv:
                v = self.tag.value
                tsv[t] = v
                logging.warning(f"{self.name} {last_v} {t} {v} "
                                "added to timeseries")
        self._timeseries = TimeSeries(tsv)
        return self._timeseries


class MPCRunner:
    def __init__(self, log_dir: str, control_tag: str,
                 history_tag: str, solve_time_tag: str, last_solve_tag: str,
                 setpoint_tag: str, result_tag: str, status_tag: str,
                 duration_tag: str, capture_tag: str, solver_timeout: int,
                 time_step: int, duration: int, age_s: int,
                 tag_info: dict[str, dict], model: dict):
        self.log_dir = log_dir
        self.control_tag = TagInt(control_tag)
        self.control_tag.add_callback(self.control_tag_callback)
        self.history_tag = TagBytes(history_tag)
        self.solve_time_tag = TagFloat(solve_time_tag)
        self.last_solve_tag = TagInt(last_solve_tag)
        self.status_tag = TagInt(status_tag)
        self.setpoint_tag = TagFloat(setpoint_tag)
        self.setpoint_tag.add_callback(self.setpoint_callback)
        self.result_tag = TagDict(result_tag)
        self.duration_tag = TagInt(duration_tag)
        self.duration_tag.add_callback(self.duration_callback)
        self.capture_tag = TagInt(capture_tag)
        self.capture_tag.add_callback(self.capture_callback)
        self.solver_timeout = solver_timeout
        self.time_step = time_step
        self.duration = duration
        self.duration_tag.value = int(duration / 3600)
        self.tags: dict[str, MPCTag] = {}
        self.find_model_tags(model, tag_info, age_s)
        self.model_config = model
        self.model = {}
        self.hydraulic_model = None
        self.saved_model_path = None
        self.site_time = TagInt('_site_time')
        self.periodic = Periodic(self.periodic_cb, 1.0)
        self.queue = asyncio.Queue()
        self.solver_running = False
        self.status_tag.value = YET_TO_RUN

    def find_model_tags(self, model, tag_info, age_s):
        """Parse the model yaml for tags."""
        for node in model.values():
            for l, w in node.items():
                if '_tag' not in l:
                    continue
                if w not in tag_info:
                    raise ValueError(f"Tag {w} not found in tags yaml")
                standardise_tag_info(w, tag_info[w])
                if l == 'time_series_tag':
                    if tag_info[w]['type'] != 'float':
                        raise ValueError(f"Time series tag {w} must be float")
                    self.tags[w] = MPCTag(w, type='float', age_s=age_s)
                elif '_tag' in l:
                    self.tags[w] = MPCTag(w, type=tag_info[w]['type'])

    def capture_callback(self, tag: TagInt):
        """Callback for the capture tag."""
        if tag.value == CAPTURE_LAST:
            self.queue.put_nowait({'action': 'capture',
                                   'reason': 'Operator request save'})

    def duration_callback(self, tag: TagInt):
        """Callback for the duration tag."""
        self.duration = tag.value * 3600

    def make_model(self, actual_time: int | None=None):
        """
        Create the model needed to run Hydraulic Model. If there is a saved
        path, read the saved model and the time parameters needed for the run.
        """
        self.model['name'] = 'Hydraulic Model'
        if actual_time is None:
            actual_time = int(time.time())
        self.model['actual_time'] = actual_time
        self.model['time_step'] = self.time_step
        self.model['duration'] = self.duration
        self.model['logdir'] = self.log_dir
        self.model['model'] = {}
        # TODO this is because of a mutation in HydraulicModel that needs
        # to be fixed.
        c = deepcopy(self.model_config)
        m = self.model['model']
        for node in c:
            m[node] = {}
            for k, v in c[node].items():
                if k == 'state':
                    if v == 'OFF':
                        v = OFF
                    elif v == 'FIXED':
                        v = FIXED
                    elif v == 'FREE':
                        v = FREE
                    else:
                        logging.error(f"Invalid state: {v}")
                        raise ValueError(f"Invalid state: {v}")
                elif k == 'time_series_tag':
                    k = 'time_series'
                    v = self.tags[v].timeseries
                elif k.endswith('_tag'):
                    parts = k[:-4].split('_')
                    idx = []
                    while parts[-1].isdigit():
                        idx.insert(0, int(parts.pop()))
                    if idx:
                        obj = m[node]['_'.join(parts)]
                        for i in idx[:-1]:
                            obj = obj[i]
                        obj[idx[-1]] = self.tags[v].value
                        continue
                    k = k[:-4]
                    v = self.tags[v].value
                m[node][k] = v
                # self.set_k_v(m, node, k, v)

    def save_model(self):
        """Save the model to a file."""
        live = Path(self.log_dir) / 'live'
        live.mkdir(parents=True, exist_ok=True)
        p = live / 'mpc_model.yaml'
        with p.open('w', encoding='utf-8') as f:
            dump(self.model, f, sort_keys=False)

    def capture_result(self):
        """Capture model result files with timestamp."""
        y, mo, d, h, m, s = time.localtime()[:6]
        day_dir = f"{y}-{mo:02d}-{d:02d}"
        time_dir = f"{h:02d}:{m:02d}:{s:02d}"
        pp = Path(self.log_dir) / 'live'
        tp = Path(self.log_dir) / day_dir / time_dir
        try:
            tp.mkdir(parents=True)
        except FileExistsError:
            logging.info(f"directory {tp} already exists, ignore request")
            return
        for f in pp.glob('mpc_*'):
            shutil.copy(f, tp / f.name)

    async def model_runner(self):
        self.control_tag.value = OFF
        while True:
            msg = await self.queue.get()
            logging.info(f"{msg['action']} {msg['reason']}")
            if msg['action'] == 'run_model':
                self.control_tag.value = RUNNING
                self.solve_time_tag.value = 0
                self.solver_running = True
                self.make_model()
                self.save_model()
                m = HydraulicModel(self.model, timeout=self.solver_timeout)
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, m.solve_lp)
                show = {
                    'actual_time': self.model['actual_time'],
                    'set_time': m.set_time,
                    'found': m.lp.found,
                    'optimum': m.lp.optimum,
                    'solutioncost': m.lp.solutioncost,
                    'results': {}
                }
                if m.lp.found:
                    self.status_tag.value = GOOD
                    self.last_solve_tag.value = int(time.time() * 1e6)
                    results = m.lp.resultsdict
                    for node in self.model['model']:
                        if 'result' in self.model['model'][node]:
                            parm = self.model['model'][node]['result']
                            show['results'][node] = results[node][parm]
                else:
                    self.status_tag.value = BAD
                self.result_tag.value = show
                self.solver_running = False
                if self.control_tag.value == RUNNING:
                    self.control_tag.value = TIMED_RUN
                if self.capture_tag.value == CONTINUOUS:
                    self.capture_result()
            elif msg['action'] == 'capture':
                self.capture_result()
                self.capture_tag.value = OFF
            else:
                logging.error(f"Unknown action: {msg['action']}")

    def control_tag_callback(self, tag: TagInt):
        """Callback for the control tag."""
        if tag.value == RUN_NOW:
            self.queue.put_nowait({'action': 'run_model',
                                   'reason': 'Operator control'})

    def setpoint_callback(self, tag: TagFloat):
        """Callback for the setpoint tag."""
        if time.time() - tag.time_us / 1e6 > 60:
            logging.warning(f"Ignored {tag.value} MW > 1 minute ago.")
            return
        if self.control_tag.value == TIMED_RUN:
            self.queue.put_nowait({'action': 'run_model',
                                   'reason': 'Setpoint changed'})
        elif self.control_tag.value == RUNNING:
            logging.warning(f"Setpoint changed {tag.value} MW while running")
            self.queue.put_nowait({'action': 'run_model',
                                   'reason': 'Setpoint changed'})

    def model_tags_callback(self, tag: TagInt | TagFloat | TagDict):
        """Single callback, connect changes to correct actions and updates."""
        pass

    async def fill_history(self, rta: Callable):
        """Fill the history tags."""
        while TagTyped.check_none_ids():
            await asyncio.sleep(0.1)
        waiting_to_fill = set()

        def fill_history_cb(tag: TagBytes):
            # packed with self.rta.value = pack('>HHH', rta_id, tagid,
            # packtype) + data
            nonlocal waiting_to_fill
            if tag.value == bytes(6):
                return
            _, tagid, packtype = unpack('>HHH', tag.value[:6])
            dtag = None
            for dtag in self.tags.values():
                if dtag.id == tagid:
                    break
            if dtag is None:
                logging.error(f"tag {tagid} not found")
                return
            logging.warning(f"Got history for {dtag.name}")
            payload = tag.value[6:]
            if packtype == 1:
                fmt = '>Qq'
            elif packtype == 2:
                fmt = '>Qd'
            else:
                logging.error(f"unknown packtype: {packtype}")
                return
            data = [unpack(fmt, payload[i:i+16])
                    for i in range(0, len(payload), 16)]
            repack_data = {}
            for time_us, value in data:
                repack_data[time_us] = value
            for time_us, value in repack_data.items():
                dtag.times_us.append(time_us)
                dtag.values.append(value)
                logging.debug(f"adding {dtag.name} {time_us} {value:.2f}")
            waiting_to_fill.remove(dtag.name)

        self.history_tag.add_callback(fill_history_cb)
        now = int(time.time() * 1000000)
        for tag in self.tags.values():
            if tag.age_us is not None:
                start_us = now - tag.age_us
                logging.info(f"request {tag.name}")
                rta(self.history_tag.name, {
                    '__rta_id__': 0,
                    'tagname': tag.name,
                    'start_us': start_us,
                    'end_us': now
                })
                waiting_to_fill.add(tag.name)
        for _ in range(10):
            await asyncio.sleep(0.5)
            if len(waiting_to_fill):
                continue
            break
        if len(waiting_to_fill):
            raise TimeoutError(f"MPC history waiting for: {waiting_to_fill}")
        self.history_tag.del_callback(fill_history_cb)
        # TODO should unsubscribe from the history tag

    async def periodic_cb(self):
        """Every second."""
        if self.control_tag.value == TIMED_RUN:
            t = time.localtime()
            if t.tm_min % 10 == 1 and t.tm_sec == 30:
                self.queue.put_nowait({'action': 'run_model',
                                       'reason': 'timed run'})
        if self.solver_running:
            self.solve_time_tag.value += 1

    async def start(self, rta: Callable):
        """Start the MPCRunner."""
        self.control_tag.value = OFF
        await self.fill_history(rta)
        await self.periodic.start()
        BusTask(self.model_runner())


class MPAnalyser:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def find_path(self, model: dict, path: str):
        """The container, key and value at '<node> <key>[i]...'."""
        node, ref = path.split(' ', 1)
        key, _, rest = ref.partition('[')
        keys = [key] + [int(i) for i in rest.rstrip(']').split('][') if i]
        obj = model['model']
        try:
            obj = obj[node]
            for k in keys[:-1]:
                obj = obj[k]
            target = obj[keys[-1]]
        except (IndexError, KeyError, TypeError) as e:
            print(obj)
            raise ValueError(f"sweep path {path} not found: {e!r}") from e
        return obj, keys[-1], target

    def get_path(self, model: dict, path: str):
        """Get the value at '<node> <key>[i]...' in the model."""
        if path == 'at.end_time':
            start = model['actual_time']
            start -= start % model['time_step']
            return start + model['duration']
        return self.find_path(model, path)[2]

    def set_path(self, model: dict, path: str, value):
        """Set the value at '<node> <key>[i]...' in the model."""
        if path == 'at.end_time':
            if isinstance(value, str) and value.endswith('h'):
                model['duration'] = int(value[:-1]) * 3600
            else:
                start = model['actual_time']
                start -= start % model['time_step']
                model['duration'] = value - start
            return
        obj, key, target = self.find_path(model, path)
        if not isinstance(target, (int, float)):
            print(target)
            raise ValueError(f"sweep path {path} does not resolve to a scalar")
        obj[key] = value

    def solver_stats(self, m: HydraulicModel):
        """Key figures from the solver output file, None if not found."""
        stats: dict = {
            'Found': m.lp.found,
            'Optimum': m.lp.optimum,
            'Cost': m.lp.solutioncost,
            'Result': m.lp.resultdesc,
            'Total Wallclock Time': None,
            'Number of analyzed nodes': None,
            'Lower Bound in Root': None,
        }
        path = m.lp.path.parent / f"{m.lp.path.name}.output"
        if not path.exists():
            return stats
        for line in path.read_text(errors='replace').splitlines():
            line = line.strip()
            for name in stats:
                if line.startswith(name):
                    value = line[len(name):].lstrip(':')
                    stats[name] = load(value, Loader=UnsafeLoader)
        return stats

    def plot(self, results: dict, title: str, value, index: int,
             config: dict, live: Path):
        """Plot the config timeseries from the results to a png."""
        limits = config['axes']
        image = self.kwargs.get('image', {})
        graph_options = {
            key: image[key]
            for key in ('width', 'height', 'smooth') if key in image
        }
        graph = Graph(
            title=title,
            **graph_options,
        )
        for i, axis in enumerate(limits):
            name, *value_range = axis
            if len(value_range) == 1:
                value_range = value_range[0]
            if i == 0 and len(value_range) > 2:
                graph.set_y_divisions(value_range)
                value_range = (min(value_range), max(value_range))
            graph.add_y_axis(
                name, value_range,
                side='lhs' if i < (len(limits) + 1) // 2 else 'rhs'
            )
        graph.set_x_divisions('2 hour')
        for entry in config['timeseries']:
            node, result, *options = entry.split(' ')
            series = sorted(results[node][result].items())
            if not series:
                continue
            graph.add_trace(
                series,
                result,
                node,
                stepped='Interpolate' not in options,
            )
        name = config['output_file'].format(sweep_value=value,
                                            sweep_index=index)
        graph.plot()
        graph.save(live / name)

    async def start(self):
        """Run the model analyser and exit."""
        model_path = self.kwargs.get('load', None)
        swept_path = self.kwargs.get('swept', 'swept')
        if model_path is None:
            raise ValueError("load is required")
        log_path = self.kwargs.get('log_path', None)
        if log_path is None:
            raise ValueError("log_path is required")
        timeout = self.kwargs.get('solver_timeout', 60)
        with open(model_path, encoding='utf-8') as f:
            model = load(f, Loader=UnsafeLoader)
        model['logdir'] = log_path
        # save so can compare
        live = Path(log_path) / swept_path
        live.mkdir(parents=True, exist_ok=True)
        p = live / 'mpc_model.yaml'
        with p.open('w', encoding='utf-8') as f:
            dump(model, f, sort_keys=False)
        # create and solve
        sweep = self.kwargs.get('sweep', None)
        if sweep is None:
            m = HydraulicModel(model, timeout)
            m.solve_lp()
            return
        config = self.kwargs['graph']
        for item in sweep:
            if not isinstance(item['values'], list):
                item['values'] = [item['values']]
            item['values'] = [
                self.get_path(model, item['path']) if v == '_' else v
                for v in item['values']
            ]
        longest = max(sweep, key=lambda item: len(item['values']))
        count = len(longest['values'])
        report = self.kwargs.get('report')
        if report is not None:
            report_path = live / report['output_file']
            with report_path.open('w', encoding='utf-8'):
                pass
        for index in range(1, count + 1):
            swept = deepcopy(model)
            swept['result_dir'] = 'swept'
            title = "Unset"
            first_value = None
            changes = []
            for item in sweep:
                values = item['values']
                value = values[min(index, len(values)) - 1]
                self.set_path(swept, item['path'], value)
                changes.append({'path': item['path'], 'value': value})
                if item is longest:
                    title = f"{item['path']} = {value}"
                    first_value = value
            m = HydraulicModel(swept, timeout)
            m.solve_lp()
            if report is not None:
                series = {}
                if m.lp.found:
                    for entry in report['timeseries']:
                        node, result = entry.split(' ')
                        series[entry] = m.lp.resultsdict[node][result]
                record = {
                    'actual_time': swept['actual_time'],
                    'sweep_index': index,
                    'changes': changes,
                    'solver': self.solver_stats(m),
                    'timeseries': series,
                }
                with report_path.open('a', encoding='utf-8') as f:
                    dump(record, f, sort_keys=False, explicit_start=True)
            if not m.lp.found:
                logging.error(f"no solution for {title}")
                continue
            self.plot(m.lp.resultsdict, title, first_value, index, config,
                      live)


class MPControl:
    """Connect to bus, run Model Predictive Control."""

    def __init__(self, bus_ip: str | None = '127.0.0.1', bus_port: int = 1324,
                 **kwargs):
        self.busclient = BusClient(bus_ip, bus_port, module='MP Control')
        self.runner = None
        self.connector_kwargs = kwargs

    async def start(self):
        await self.busclient.start()
        self.runner = MPCRunner(**self.connector_kwargs)
        await self.runner.start(self.busclient.rta)
