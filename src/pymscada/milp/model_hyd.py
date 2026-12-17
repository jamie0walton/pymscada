"""An hydraulic LP modelling object."""
import bisect
import logging
import time
from pathlib import Path
import shutil
from yaml import dump
from pymscada.milp.model import LpModel
from pymscada.misc import (interp, interp_check_ok, interp_step, tod_to_xs_ys,
                           bid_period, day_seconds)


OFF = 0
FIXED = 1
FREE = 2


class TimeSeries():
    """Stepped series: ``series`` maps ``time_us`` to value; value holds from
    that time until the next key. Duplicate ``time_us`` in ``set``: latest
    wins. Assign ``value`` only while ``series`` is empty; stores at
    ``time_us`` 0. ``get(t)``: before first key returns first value; after
    last returns last value."""

    def __init__(
            self,
            time_series: float | int | dict[int, float] | None = None) -> None:
        self._value = None
        self.series: dict[int, float] = {}
        if time_series is not None:
            if isinstance(time_series, float) or isinstance(time_series, int):
                self.series[0] = float(time_series)
            else:
                self.series.update(time_series)

    def __getstate__(self):
        return {'_value': self._value, 'series': dict(self.series)}

    def __setstate__(self, state):
        self._value = state['_value']
        self.series = {
            int(k): float(v) for k, v in state['series'].items()}

    @property
    def value(self) -> float:
        if self._value is None:
            raise ValueError('TimeSeries value is None.')
        return self._value

    @value.setter
    def value(self, new_value: float) -> None:
        if self.series:
            raise ValueError(
                'TimeSeries has history; use set({time_us: value}).')
        self._value = new_value
        self.series[0] = new_value

    def get(self, time: int) -> float:
        if not self.series:
            raise ValueError('TimeSeries has no values.')
        series_times = sorted(self.series.keys())
        index = bisect.bisect_right(series_times, time) - 1
        if index < 0:
            return self.series[series_times[0]]
        return self.series[series_times[index]]

    def set(self, time_series: dict[int, float]) -> None:
        """Merge ``time_us`` -> value; duplicate keys: latest wins."""
        self.series.update(time_series)

    def times(self):
        return sorted(self.series.keys())

    def values(self):
        values = []
        for t in sorted(self.series.keys()):
            values.append(self.series[t])
        return values


class HydraulicModel():
    """
    MILP Solver for hydraulic / generation scheduling.

    add_element      for adding hydraulic components to the model
     - valve        either as free or to follow a measured flow
     - river        adds a flow delay line
     - summing      sums flows at a node, must flow into one river
     - storage      reservoirs
     - weir         spill flow with respect to level
     - generator    either as free or to follow fixed output
     - cost         simple cost
     - bid_offer    fixed for a period then free
     - revenue      value of generation WRT time of day
     - profile      lake target WRT time of day
     - outage       mode changes for generators
     - accumulator  integrates a source over time
     - end_state    final state of the model
     - forecast     adds costs given a pre-known forecast time series
     - average      cost on the mean of an element differing from a target
    """

    def __init__(self, config, timeout=30):
        """MILP Solver."""
        self.name = config['name']
        self.time_step = config['time_step']
        self.duration = config['duration']
        self.actual_time = config['actual_time']
        self.model: dict[str, Constraint] = {}
        root = Path(config['logdir'])
        if not root.exists():
            raise NotADirectoryError(root.absolute())
        live = root / config.get('result_dir', 'live')
        live.mkdir(parents=True, exist_ok=True)
        self.path = live / 'mpc_solver'
        self.logpath = root
        self.timeout = timeout
        self.lp = LpModel()
        self.costs = []
        self.start_time = 0
        self.end_time = 0
        self.times: list[int] = []
        for e in config['model']:
            self.add_element(e, config['model'][e])
        for e in self.model.values():
            e.link(self)

    def set_actual_time(self, actual_time):
        self.actual_time = actual_time

    def remove_result(self):
        """Clean the working directory of result files."""
        self.lp.remove_result()

    def save_state(self):
        """Save working state."""
        snap = {
            "at": {
                "start_time": self.start_time,
                "actual_time": self.actual_time,
                "set_time": self.set_time,
                "end_time": self.end_time
            },
            "model": self.model,
            # "modelhistory": self.history,
            "resultsdict": self.lp.resultsdict,
            "resultsraw": self.lp.results
        }
        fh = open(self.path.parent / f"{self.path.name}.yaml", 'w')
        dump(snap, fh)
        fh.close()

    def capture_result(self):
        """Save the solver files for postmortem analysis."""
        y, mo, d, h, mi, s = time.localtime()[:6]
        time_dir = f"{y}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"
        if self.logpath is None or not self.logpath.exists() or\
                not self.logpath.is_dir():
            return
        dest = self.logpath / time_dir
        try:
            dest.mkdir()
        except FileExistsError:
            logging.info(f"directory {dest} already exists, skip capture")
            return
        for f in [
            self.path.parent / f"{self.path.name}.rows_cols",
            self.path.parent / f"{self.path.name}.debug",
            self.path.parent / f"{self.path.name}.lp",
            self.path.parent / f"{self.path.name}.yaml",
            self.path.parent / f"{self.path.name}.output",
            self.path.parent / f"{self.path.name}.param"
        ]:
            try:
                shutil.copy(f, dest / f.name)
            except OSError:
                logging.warning(f"could not move {f} to log")

    def add_element(self, name: str, e: dict):
        """Configure a model node to be a particular type."""
        if e['type'] == 'valve':
            self.model[name] = Valve(name=name, **e)
        elif e['type'] == 'summing':
            self.model[name] = Summing(name=name, **e)
        elif e['type'] == 'storage':
            self.model[name] = Storage(name=name, **e)
        elif e['type'] == 'river':
            self.model[name] = River(name=name, **e)
        elif e['type'] == 'weir':
            self.model[name] = Weir(name=name, **e)
        elif e['type'] == 'generator':
            self.model[name] = Generator(name=name, **e)
        elif e['type'] == 'cost':
            self.model[name] = Cost(name=name, **e)
        elif e['type'] == 'consent':
            self.model[name] = Consent(name=name, **e)
        elif e['type'] == 'bid_offer':
            self.model[name] = BidOffer(name=name, **e)
        elif e['type'] == 'bid_fixed':
            self.model[name] = BidFixed(name=name, **e)
        elif e['type'] == 'relation':
            self.model[name] = Relation(name=name, **e)
        elif e['type'] == 'delta_cost':
            self.model[name] = DeltaCost(name=name, **e)
        elif e['type'] == 'change_cost':
            self.model[name] = ChangeCost(name=name, **e)
        elif e['type'] == 'step_cost':
            self.model[name] = StepCost(name=name, **e)
        elif e['type'] == 'revenue_profile':
            self.model[name] = RevenueProfile(name=name, **e)
        elif e['type'] == 'profile':
            self.model[name] = StorageProfile(name=name, **e)
        elif e['type'] == 'limit_profile':
            self.model[name] = LimitProfile(name=name, **e)
        elif e['type'] == 'match':
            self.model[name] = Match(name=name, **e)
        elif e['type'] == 'time_profile':
            self.model[name] = TimeProfile(name=name, **e)
        elif e['type'] == 'add':
            self.model[name] = Add(name=name, **e)
        elif e['type'] == 'accumulator':
            self.model[name] = Accumulator(name=name, **e)
        elif e['type'] == 'end_state':
            self.model[name] = EndState(name=name, **e)
        elif e['type'] == 'forecast':
            self.model[name] = Forecast(name=name, **e)
        elif e['type'] == 'average':
            self.model[name] = Average(name=name, **e)
        else:
            logging.critical(f"{name} type {e['type']} does not exist")

    def solve_lp(self):
        """
        Make and solve the MILP.

        model must already be defined, this makes the LP for a given
        time period. Default actual_time is the system time.time()
        minimum is time_step=1 (but keep at 600) and duration=1
        """
        # calculate the times
        # start_time
        # +   actual_time
        # +   |set_time
        # +   ||       +            + end_time
        # +   ||       +            +
        self.start_time = self.actual_time - self.actual_time % self.time_step
        if self.duration > 1:
            if self.actual_time == self.start_time:
                self.actual_time += 1  # just shift out of the way
            elif self.actual_time == self.start_time + self.time_step - 1:
                self.actual_time -= 1  # doesn't matter if off by 10-20 seconds
        self.set_time = self.actual_time + 1
        self.end_time = self.start_time + self.duration
        if self.end_time <= self.set_time:
            raise ValueError(f'{self.name} duration too short.')
        # collect a set of times for using in modelling
        time_set = set()
        for t in range(self.start_time, self.end_time, self.time_step):
            time_set.add(t)
        time_set.add(self.actual_time)
        time_set.add(self.set_time)
        time_set.add(self.end_time)
        self.times = sorted(time_set)
        # Build the model
        self.lp = LpModel(
            f"{self.name} {self.actual_time}",
            filename=str(self.path),
            timeout=self.timeout
        )
        for e in self.model:
            self.model[e].validation_check(self)
            self.model[e].create_lp(self)
        logging.info("MILP add costs")
        if len(self.costs) == 0:
            logging.warning('MILP has no costs - not running')
            return
        self.lp.add_row(self.costs, 'N')
        self.costs = []  # memory leak otherwise, TO DO look for more
        logging.info(f"Actual time:{self.actual_time} MILP write MPS")
        self.lp.write_mps()
        self.lp.solve_mps()
        for e in self.model:
            self.model[e].post_process(self)
        self.lp.parse_mps()
        self.save_state()

    def add_cost(self, name):
        """
        Add a cost to the MILP.

        tuple of multiplier, cost or just cost.
        """
        if type(name) == tuple:
            if name[0] is None:
                print('oops')
            self.costs.append(name[0])
            self.costs.append(name[1])
        else:
            self.costs.append(name)


class Constraint():
    """
    Base class for hydraulic nodes.

    Provides a consistent way of addressing source and destination nodes,
    handling flows and providing standard names to make cross-connecting
    limits more likely to succeed.
    """

    def __init__(self, **kwargs):
        """Constraint init."""
        self.name: str = ''
        self.type: str = ''
        self.time_series: TimeSeries | None = None
        self.source: str | None = None
        self.destination: str | None = None
        self.inflows = []
        self.outflows = []
        self.elements = []
        self.costs = None
        self.min = None
        self.max = None
        self.setpoint = None
        self.lowcost = None
        self.highcost = None
        self.ranges = []  # permitted operating ranges
        self.runningcost = None
        self.history: TimeSeries = TimeSeries()
        self.result = None  # TODO remove kwargs approach. result does not exist.
        for k in kwargs:
            if hasattr(self, k):
                setattr(self, k, kwargs[k])
            else:
                logging.critical(f"Node {self.name} has no {k}")

    def link(self, m: HydraulicModel):
        """Make source / destination connections between nodes."""
        if self.source is not None:
            m.model[self.source].outflows.append(self.name)
        if self.destination is not None:
            m.model[self.destination].inflows.append(self.name)

    def validation_check(self, m: HydraulicModel):
        return

    def create_lp(self, m: HydraulicModel):
        logging.error('Must have custom LP building routine')

    def post_process(self, m: HydraulicModel):
        if self.time_series is None:
            return
        for t in m.times:
            if self.default_name(t) in m.lp.results:
                value = m.lp.results[self.default_name(t)]
                self.time_series.set({t: value})

    def add_limit_costs(self, m: HydraulicModel, t: int):
        if self.costs is not None:
            cost = self.cost_name(t)
            xs = self.costs[0]  # [self._volume(wl) for wl in self.costs[0]]
            ys = self.costs[1]
            m.add_cost(cost)
            m.lp.add_sos2_disc(self.default_name(t), xs, cost, ys)
        if len(self.elements) == 0:
            elements = [self.default_name(t)]
        else:
            elements = [m.model[e].default_name(t) for e in self.elements]
        if self.min is not None:
            m.lp.add_row(elements, 'G', self.min)
        if self.max is not None:
            m.lp.add_row(elements, 'L', self.max)
        if self.lowcost is not None:
            if self.setpoint is None:
                raise SystemExit(f"{self.name} lowcost must have setpoint")
            cost = self.pos_cost_name(t)
            m.add_cost((self.lowcost, cost))
            m.lp.add_row(elements, cost, 'G', self.setpoint)
        if self.highcost is not None:
            if self.setpoint is None:
                raise SystemExit(f"{self.name} highcost must have setpoint")
            cost = self.neg_cost_name(t)
            m.add_cost((self.highcost, cost))
            m.lp.add_row(elements, -1, cost, 'L', self.setpoint)

    def add_ranges(self, m: HydraulicModel, t: int):
        # A single range is just a simple min / max
        if len(self.ranges) == 1:
            m.lp.add_row(self.default_name(t), 'G', self.ranges[0][0])
            m.lp.add_row(self.default_name(t), 'L', self.ranges[0][1])
        # Two ranges are semi-continuous
        elif len(self.ranges) == 2:
            if len(self.ranges[0]) == 1:
                m.lp.add_semi(self.default_name(t), self.ranges[1][0],
                              self.ranges[1][1], self.running_bv_name(t))
                if self.runningcost is not None:
                    m.add_cost((self.runningcost, self.running_bv_name(t)))
            else:
                logging.warning(f"NOT IMPLEMENTED range {self.name}")

    def range_conform(self, value):
        """Make values conform to a range, avoids solves going infeasible."""
        r = self.ranges
        if len(r[0]) == 1:
            if value < r[1][0] / 2:
                return 0.0
            elif value < r[1][0]:
                return r[1][0]
            elif value < r[1][1]:
                return value
            else:  # value must be > ranges[1][1]
                if len(r) == 2:  # no additional range
                    return r[1][1]
                elif len(r) == 3:
                    if value < (r[2][0] - r[1][1]) / 2 + r[1][1]:
                        return r[1][1]
                    elif value < r[2][0]:
                        return r[2][0]
                    elif value < r[2][1]:
                        return value
                    else:  # must be higher
                        return r[2][1]
        elif len(r[0]) == 2:
            if value < r[0][0]:
                return r[0][0]
            elif value < r[0][1]:
                return value
            else:
                if len(r) == 1:  # no additional range
                    return r[0][1]
                elif len(r) == 2:
                    if value < (r[1][0] - r[0][1]) / 2 + r[0][1]:
                        return r[0][1]
                    elif value < r[1][0]:
                        return r[1][0]
                    elif value < r[1][1]:
                        return value
                    else:  # must be higher
                        return r[1][1]

    def default_name(self, time):
        return f"{self.name}__DEFAULT__{time}"

    def running_bv_name(self, time):
        return f"{self.name}__Running_BV__{time}"

    def off_bv_name(self, time):
        return f"{self.name}__Off_BV__{time}"

    def flow_name(self, time):
        return f"{self.name}__Flow__{time}"

    def flow_bv_name(self, time):
        return f"{self.name}__Flow_BV__{time}"

    def inflow_name(self, time):
        return f"{self.name}__Flow_in__{time}"

    def average_inflow_name(self, time):
        return f"{self.name}__AverageFlow_in__{time}"

    def outflow_name(self, time):
        return f"{self.name}__Flow_out__{time}"

    def average_outflow_name(self, time):
        return f"{self.name}__AverageFlow_out__{time}"

    def power_name(self, time):
        return f"{self.name}__Power__{time}"

    def volume_name(self, time):
        return f"{self.name}__Volume__{time}"

    def level_name(self, time):
        return f"{self.name}__Level__{time}"

    def cost_name(self, time):
        return f"{self.name}__Cost__{time}"

    def revenue_name(self, time):
        return f"{self.name}__Revenue__{time}"

    def pos_cost_name(self, time):
        return f"{self.name}__Cost_pos__{time}"

    def neg_cost_name(self, time):
        return f"{self.name}__Cost_neg__{time}"

    def pos_limit_name(self, time):
        return f"{self.name}__Limit_pos__{time}"

    def neg_limit_name(self, time):
        return f"{self.name}__Limit_neg__{time}"

    def pos_lake_profile_name(self, time):
        return f"{self.name}__Profile_pos__{time}"

    def neg_lake_profile_name(self, time):
        return f"{self.name}__Profile_neg__{time}"

    def pos_power_delta_name(self, time):
        return f"{self.name}__PowerDelta_pos__{time}"

    def neg_power_delta_name(self, time):
        return f"{self.name}__PowerDelta_neg__{time}"

    def pos_power_chg_name(self, time):
        return f"{self.name}__PowerChg_pos__{time}"

    def neg_power_chg_name(self, time):
        return f"{self.name}__PowerChg_neg__{time}"

    def pos_slack_name(self, time):
        return f"{self.name}__SLACK_pos__{time}"

    def neg_slack_name(self, time):
        return f"{self.name}__SLACK_neg__{time}"


class Summing(Constraint):
    """
    Enforce equality on nodes at a junction.

    Note that negative flows in history can cause infeasibility
    There *MUST* be one River in the outflows
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.inflows = []
        self.outflows = []
        self.slack = False
        super().__init__(**kwargs)
        pass

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            flows = []
            averages = []
            for flow in self.inflows:
                if m.model[flow].type == 'river':
                    flows.append(m.model[flow].outflow_name(t))
                    averages.append(m.model[flow].average_outflow_name(t))
                else:
                    flows.append(m.model[flow].flow_name(t))
                    averages.append(m.model[flow].flow_name(t))
            for flow in self.outflows:
                if m.model[flow].type == 'river':
                    flows.append(-1.0)
                    flows.append(m.model[flow].inflow_name(t))
                    averages.append(-1.0)
                    averages.append(m.model[flow].average_inflow_name(t))
                else:
                    flows.append(-1.0)
                    flows.append(m.model[flow].flow_name(t))
                    averages.append(-1.0)
                    averages.append(m.model[flow].flow_name(t))
            m.lp.add_row(flows, 'E', 0.0)
            if any(m.model[flow].type == 'river' for flow in self.outflows):
                m.lp.add_row(averages, 'E', 0.0)


class Storage(Constraint):
    """
    Accumulates the inflow differences into a volume.

    River outflow is not permitted.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.inflows = []
        self.outflows = []
        self._vol = 0
        self.LV = []
        super().__init__(**kwargs)
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a level time_series.')
        self.LV_xs = [x[0] for x in self.LV]
        self.LV_ys = [x[1] for x in self.LV]
        if not interp_check_ok(self.LV_xs, self.LV_ys):
            raise ValueError(f'{self.name} invalid LV (Xs not strictly '
                             'increasing)')
        if self.costs is not None:
            self.costs[0] = [self.volume(wl) for wl in self.costs[0]]
        if self.min is not None:
            self.min = self.volume(self.min)
        if self.max is not None:
            self.max = self.volume(self.max)
        if self.setpoint is not None:
            self.setpoint = self.volume(self.setpoint)

    def default_name(self, time):
        return super().volume_name(time)

    def level(self, volume):
        return interp(volume, self.LV_ys, self.LV_xs)

    def volume(self, level):
        return interp(level, self.LV_xs, self.LV_ys)

    def validation_check(self, m: HydraulicModel):
        if self.costs is not None:
            if self.costs[0][0] != self.LV_ys[0] or \
                    self.costs[0][-1] != self.LV_ys[-1]:
                raise ValueError(
                    f'{self.name} costs must cover the full LV range.')

    def create_lp(self, m: HydraulicModel):
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a level time_series.')
        level = self.time_series.get(m.actual_time)
        self._vol = self.volume(level)
        for ti, t in enumerate(m.times):
            if t < m.actual_time:
                continue
            if t == m.actual_time:
                m.lp.add_row(self.volume_name(t), 'E', self._vol)
            else:
                t_prior = m.times[ti - 1]
                dt = t - t_prior
                flows = []
                for flow in self.inflows:
                    inflow = m.model[flow]
                    flows.append(dt)
                    if inflow.type == 'river':
                        flows.append(inflow.average_outflow_name(t_prior))
                    else:
                        flows.append(inflow.flow_name(t_prior))
                for flow in self.outflows:
                    outflow = m.model[flow]
                    flows.append(-dt)
                    if outflow.type == 'river':
                        flows.append(outflow.inflow_name(t_prior))
                    else:
                        flows.append(outflow.flow_name(t_prior))
                m.lp.add_row(flows, self.volume_name(t_prior),
                             -1, self.volume_name(t), 'E', 0)
                self.add_limit_costs(m, t)

    def post_process(self, m: HydraulicModel):
        for t in m.times:
            if self.volume_name(t) in m.lp.results:
                volume = m.lp.results[self.volume_name(t)]
                level = self.level(volume)
                m.lp.results[self.level_name(t)] = level
                if self.time_series is None:
                    continue
                self.time_series.set({t: level})


class StorageProfile(Constraint):
    """
    Sets a target level for the reservoir.

    For a rising level there is a cost for being below the target but NO cost
    for being above it. This works better than a revenue cost effectively
    bringing the planning to the present time in the solve shortening the
    solve period needed for an effective solution.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.element = None
        self.timeofday = []
        self.LV = []
        super().__init__(**kwargs)
        self.LV_xs = [x[0] for x in self.LV]
        self.LV_ys = [x[1] for x in self.LV]
        if not interp_check_ok(self.LV_xs, self.LV_ys):
            raise ValueError(f'{self.name} invalid LV (Xs not strictly '
                             'increasing)')
        # convert levels to volumes
        for e in self.timeofday:
            e[1] = interp(e[1], self.LV_xs, self.LV_ys)
        # make a copy to make it easy to interpolate levels
        self._tod_xs, self._tod_ys = tod_to_xs_ys(self.timeofday)
        pass

    def default_name(self, time):
        return super().volume_name(time)

    def validation_check(self, m: HydraulicModel):
        if self.costs is not None:
            if self.costs[0][0] != self.LV_xs[0] or \
                    self.costs[0][-1] != self.LV_xs[-1]:
                raise ValueError(
                    f'{self.name} costs must cover the full LV range.')

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            if t < m.set_time:
                continue
            sec_into_day = day_seconds(t)
            # Assumes the calling function does not screw up with DST
            lake_target = interp(
                sec_into_day,
                self._tod_xs,
                self._tod_ys
            )
            # lake_target_level = interp(lake_target, self.LV_ys, self.LV_xs)
            # logging.info(f"target at {t} is {lake_target_level:.3f}")
            lake_next = interp(
                sec_into_day + m.time_step,
                self._tod_xs,
                self._tod_ys
            )
            m.lp.add_row(
                m.model[self.element].volume_name(t),
                self.neg_lake_profile_name(t),
                -1.0, self.pos_lake_profile_name(t),
                'E', lake_target
            )
            if lake_next > lake_target:  # want lake level increasing
                m.add_cost((self.cost, self.neg_lake_profile_name(t)))
                if self.lowcost != 0.0:
                    m.add_cost((self.lowcost, self.pos_lake_profile_name(t)))
            else:  # want lake level decreasing - but less so
                m.add_cost((self.cost, self.pos_lake_profile_name(t)))
                if self.lowcost != 0.0:
                    m.add_cost((self.lowcost, self.neg_lake_profile_name(t)))
        pass

    def post_process(self, m: HydraulicModel):
        pass


class River(Constraint):
    """
    River is a simple delay line.

    Flow is split into inflow and outflow. outflow is set equal to the old
    inflow value creating links between time periods
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.delay = 0
        self.limitcost = 1000000.0
        super().__init__(**kwargs)
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a flow time_series.')

    def default_name(self, time):
        return super().inflow_name(time)

    def validation_check(self, m: HydraulicModel):
        if self.delay < 0:
            raise ValueError(f'{self.name} delay must not be negative.')

    def create_lp(self, m: HydraulicModel):
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a flow time_series.')
        # work from the outflow time
        for index, t in enumerate(m.times):
            if t < m.actual_time:
                continue
            t_prev = t - self.delay
            # a future that depends on the actual_time should be set_time
            # so that a control action can make a difference.
            t_next = (m.times[index + 1] if index + 1 < len(m.times)
                      else t + 1)
            end = t_next - self.delay
            duration = t_next - t
            times = {t_prev, end}
            times.update(value for value in self.time_series.times()
                         if t_prev < value < end and value < m.set_time)
            times.update(value for value in m.times
                         if t_prev < value < end and value >= m.set_time)
            times = sorted(times)
            row = [1.0, self.average_outflow_name(t)]
            history = 0.0
            for start, stop in zip(times, times[1:]):
                weight = (stop - start) / duration
                if start < m.set_time:
                    history += weight * self.time_series.get(start)
                else:
                    source = bisect.bisect_right(m.times, start) - 1
                    name = self.average_inflow_name(m.times[source])
                    row.extend([-weight, name])
            m.lp.add_row(row, 'E', history)
            if self.source is None or m.model[self.source].type != 'summing':
                m.lp.add_row(self.average_inflow_name(t), -1,
                             self.inflow_name(t), 'E', 0.0)
            if t_prev < m.set_time:
                m.lp.add_row(self.outflow_name(t), 'E',
                             self.time_series.get(t_prev))
            else:
                source = bisect.bisect_right(m.times, t_prev) - 1
                m.lp.add_row(self.outflow_name(t), -1,
                             self.inflow_name(m.times[source]), 'E', 0.0)
            # if t == m.set_time:
            #     m.lp.add_between(self.inflow_name(t),
            #                      self.inflow_name(t_prev),
            #                      self.inflow_name(t_prev + self.delay))
            self.add_limit_costs(m, t)


class Valve(Constraint):
    """
    Valve discharging into free air.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.state = OFF
        self.flow = None
        self.ramp_up = None  # m3/s per hour
        self.ramp_down = None  # m3/s per hour
        self.ramp_cost = None  # cost per m3/s over a ramp, None is hard
        self.cost = None  # cost per m3/s hour of flow
        super().__init__(**kwargs)
        if self.flow is None and self.time_series is None and \
                self.state != FREE:
            raise ValueError(f'{self.name} must have a flow time_series.')

    def default_name(self, time):
        return super().flow_name(time)

    def add_ramps(self, m: HydraulicModel, t: int, t_prior: int):
        dt = (t - t_prior) / 3600
        f, f_prior = self.flow_name(t), self.flow_name(t_prior)
        ramps = (
            ('Up', self.ramp_up, f, f_prior),
            ('Down', self.ramp_down, f_prior, f),
        )
        for name, ramp, hi, lo in ramps:
            if ramp is None:
                continue
            row = [hi, -1.0, lo]
            if self.ramp_cost is not None:
                slack = m.lp.get_unique_var(f'{self.name}_Ramp{name}', t)
                row += [-1.0, slack]
                m.add_cost((self.ramp_cost, slack))
            m.lp.add_row(*row, 'L', ramp * dt)

    def create_lp(self, m: HydraulicModel):
        for ti, t in enumerate(m.times):
            if self.flow is not None:
                flow = self.flow
            elif self.time_series is not None:
                flow = self.time_series.get(t)
            else:
                flow = None
        # TODO work out how to handle negatives.
            if flow is not None and flow < 0.001:
                flow = 0.0
            if self.cost is not None and ti + 1 < len(m.times):
                dt = (m.times[ti + 1] - t) / 3600
                m.add_cost((self.cost * dt, self.flow_name(t)))
            if flow is not None and t <= m.actual_time:
                m.lp.add_row(self.flow_name(t), 'E', flow)
            elif self.state == OFF:
                m.lp.add_row(self.flow_name(t), 'E', 0)
            elif self.state == FIXED:
                m.lp.add_row(self.flow_name(t), 'E', flow)
            elif self.state == FREE:
                self.add_ranges(m, t)
                self.add_limit_costs(m, t)
                # first step is from start_time, not the 1 s earlier actual
                t_prior = m.start_time if t == m.set_time else m.times[ti - 1]
                self.add_ramps(m, t, t_prior)
            else:
                logging.error(f"{self.name} invalid state: {self.state}")


class Weir(Constraint):
    """
    Ties flow to reservoir level via a head/flow (HQ) curve.

    ``weight`` blends this period's volume with the prior period's volume
    (weight * current + (1 - weight) * prior) before the HQ lookup. This
    damps the flow response so long time_step solves with small volumes
    stay numerically stable. weight=1 (default) uses current volume only,
    matching the unweighted behaviour.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.HQ = []
        self.weight = 1.0
        super().__init__(**kwargs)
        if not 0.5 <= self.weight <= 1.0:
            # doing a sweep in tests showed unstable if < 0.5 so it's invalid
            raise ValueError(f'{self.name} weight must be between 0.5 and 1.')
        self.HQ_xs = [x[0] for x in self.HQ]
        self.HQ_ys = [x[1] for x in self.HQ]

    def default_name(self, time):
        return super().flow_name(time)

    def weighted_volume_name(self, time):
        return f"{self.name}__WeightedVolume__{time}"

    def validation_check(self, m: HydraulicModel):
        if self.source is None:
            raise ValueError(f'{self.name} must have a source.')
        source = m.model[self.source]
        if not isinstance(source, (Storage, StorageProfile)):
            raise ValueError(
                f'{self.name} source must be a Storage or StorageProfile.')
        if self.HQ_xs[0] != source.LV_xs[0] or \
                self.HQ_xs[-1] != source.LV_xs[-1]:
            raise ValueError(
                f'{self.name} HQ range must match the source LV range.')

    def create_lp(self, m: HydraulicModel):
        if self.source is None:
            raise ValueError(f'{self.name} must have a source.')
        source = m.model[self.source]
        if not isinstance(source, Storage):
            raise ValueError(f'{self.name} source must be a Storage instance.')
        # convert heads to the source's volume units for the SOS2 tie
        volumes = [source.volume(head) for head in self.HQ_xs]
        if source.time_series is None:
            raise ValueError(f'{source.name} must have a level time_series.')
        t_prior = None
        for t in m.times:
            if t < m.set_time:
                level = source.time_series.get(t)
                flow = max(self.HQ_ys[0],
                           interp(level, self.HQ_xs, self.HQ_ys))
                m.lp.add_row(self.flow_name(t), 'E', flow)
                continue
            if self.weight >= 1.0 or t_prior is None:
                volume_name = source.volume_name(t)
            else:
                volume_name = self.weighted_volume_name(t)
                m.lp.add_row(
                    self.weight, source.volume_name(t),
                    1.0 - self.weight, source.volume_name(t_prior),
                    -1, volume_name,
                    'E', 0.0)
            m.lp.add_sos2(volume_name, volumes,
                          self.flow_name(t), self.HQ_ys)
            t_prior = t
            self.add_limit_costs(m, t)


class Generator(Constraint):
    """Ties flow to generation. Generation is slack."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.state = FREE
        self.stop = False
        self.startlimit = []
        self.rangelimit = []
        self.ramp_up = None  # MW per hour
        self.ramp_down = None  # MW per hour
        self.ramp_cost = None  # cost per MW over a ramp, None is a hard limit
        self.PQ = []
        super().__init__(**kwargs)
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a power time_series.')
        self.PQ_xs = [x[0] for x in self.PQ]
        self.PQ_ys = [x[1] for x in self.PQ]

    def default_name(self, time):
        return super().power_name(time)

    def add_ramps(self, m: HydraulicModel, t: int, t_prior: int):
        dt = (t - t_prior) / 3600
        p, p_prior = self.power_name(t), self.power_name(t_prior)
        semi = len(self.ranges) == 2 and len(self.ranges[0]) == 1
        pmax = self.ranges[-1][1] if semi else 0.0
        ramps = (
            ('Up', self.ramp_up, p, p_prior, self.running_bv_name(t_prior)),
            ('Down', self.ramp_down, p_prior, p, self.running_bv_name(t)),
        )
        for name, ramp, hi, lo, bv in ramps:
            if ramp is None:
                continue
            row = [hi, -1.0, lo]
            rhs = ramp * dt
            if semi:
                row += [pmax - ramp * dt, bv]
                rhs = pmax
            if self.ramp_cost is not None:
                slack = m.lp.get_unique_var(f'{self.name}_Ramp{name}', t)
                row += [-1.0, slack]
                m.add_cost((self.ramp_cost, slack))
            m.lp.add_row(*row, 'L', rhs)

    def create_lp(self, m: HydraulicModel):
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a power time_series.')
        for ti, t in enumerate(m.times):
            power = self.time_series.get(t)
            if self.state == FREE:
                self.add_ranges(m, t)
            power = self.range_conform(power)
            if t >= m.set_time and self.state == FREE:
                t_prior = m.start_time if t == m.set_time else m.times[ti - 1]
                self.add_ramps(m, t, t_prior)
                if t == m.times[-1]:
                    m.lp.add_row(self.power_name(t), -1,
                                 self.power_name(t_prior), 'E', 0.0)
            if t < m.set_time:
                m.lp.add_row(self.power_name(t), 'E', power)
            elif self.state == OFF:
                m.lp.add_row(self.power_name(t), 'E', 0)
            elif self.state == FIXED:
                m.lp.add_row(self.power_name(t), 'E', power)
            # Always calculate flow from power
            m.lp.add_sos2(self.power_name(t), [x[0] for x in self.PQ],
                          self.flow_name(t), [x[1] for x in self.PQ])
        if self.state == FREE and len(self.startlimit) == 3:
            # need COS leading up to now
            pre_times = [m.start_time - i * m.time_step for i in
                         range(self.startlimit[1] // m.time_step - 1, 0, -1)]
            if self.time_series is None:
                raise ValueError(f'{self.name} must have a power time_series.')
            for t in pre_times:
                power = self.range_conform(self.time_series.get(t))
                m.lp.add_row(self.power_name(t), 'E', power)
                self.add_ranges(m, t)
            cos_lists = [[]]
            lim_lists = {}
            # collect a list of times for COS detection
            # collect a list of time ranges where COS is limited
            for t in pre_times + m.times:
                cos_lists[-1].append(t)
                cos_lists.append([t])
                for lim_t in lim_lists.keys():
                    if t > lim_t and t < lim_t + self.startlimit[1]:
                        lim_lists[lim_t].append(t)
                if t not in lim_lists:
                    lim_lists[t] = [t]
            cos_lists.pop()
            cos_lists.pop(0)
            # apply the COS detection and limiting
            for t1, t2 in cos_lists:
                bv1 = self.running_bv_name(t1)
                bv2 = self.running_bv_name(t2)
                m.lp.add_row(bv1, -1, bv2, f"{bv1}__COS_pos__",
                             -1, f"{bv1}__COS_neg__", 'E', 0.0)
            for times in lim_lists.values():
                cos = []
                for t in times:
                    bv1 = self.running_bv_name(t)
                    cos.append(f"{bv1}__COS_pos__")
                    cos.append(f"{bv1}__COS_neg__")
                c1 = m.lp.get_unique_var('COS', t)
                m.lp.add_row(cos, -1.0, c1, 'L', self.startlimit[0])
                m.add_cost((self.startlimit[2], c1))
        pass


class Cost(Constraint):
    """Simple cost."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = None
        self.measurement = None
        self.timeofday = []
        super().__init__(**kwargs)
        self._tod_xs, self._tod_ys = tod_to_xs_ys(self.timeofday)

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            if t < m.set_time:
                continue
            sec_into_day = day_seconds(t)
            ylim = interp_step(sec_into_day, self._tod_xs, self._tod_ys)
            costlist = []
            for e in self.elements:
                costlist.append(m.model[e].default_name(t))
            m.lp.add_row(
                costlist,
                self.neg_cost_name(t),
                -1, self.pos_cost_name(t),
                'E', ylim  # target
            )
            # add the cost to the objective function
            m.add_cost((self.cost, self.pos_cost_name(t)))
            m.add_cost((self.cost, self.neg_cost_name(t)))
        pass


class Consent(Constraint):
    """Resource consent limit."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = None
        # self.elements = None  # TODO check these are unique
        self.day = 0.0
        self.night = 0.0
        super().__init__(**kwargs)

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            if t < m.set_time:
                continue
            # find the target setpoint from the time series
            tod = time.localtime(t)
            min_flow = self.day
            if tod.tm_hour < 7 or tod.tm_hour >= 19:
                min_flow = self.night
            # build the costs to watch
            elements = []
            for e in self.elements:
                if m.model[e].type == 'river':
                    elements.append(m.model[e].outflow_name(t))
                elif m.model[e].type in ['weir', 'generator', 'valve']:
                    elements.append(m.model[e].flow_name(t))
            if self.cost is None:
                m.lp.add_row(elements, 'G', min_flow)
            else:
                m.lp.add_row(elements, self.neg_cost_name(t), 'G', min_flow)
                m.add_cost((self.cost, self.neg_cost_name(t)))
        pass


class BidOffer(Constraint):
    """WITS market offer."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.band = 1.0
        self.states = []
        self.outage = {}
        self.active_bid = 10.0
        self.bid_offer = {}
        self.window = 3720
        super().__init__(**kwargs)
        pass

    def create_lp(self, m: HydraulicModel):
        lock_time = m.actual_time + self.window
        for t in m.times:
            if t < m.set_time:
                continue
            period = bid_period(t)
            index = next(i for i, v in enumerate(self.outage['times']) 
                         if t >= v)
            setpoint = self.outage['setpoint'][index]
            c1 = None
            c2 = None
            c3 = f'Gen__Bid__{period}'
            elements = [m.model[x].power_name(t) for x in self.elements]
            if self.states[setpoint] == 0:
                m.lp.add_row(elements, 'E', 0)
                m.lp.add_row(c3, 'E', 0)
                continue
            elif self.states[setpoint] == 'OFF':
                m.lp.add_row(c3, 'E', 0)
                continue
            if t == m.set_time:
                c1 = m.lp.get_unique_var('_Bid_lim_lo_TPdispatch', t)
                c2 = m.lp.get_unique_var('_Bid_lim_hi_TPdispatch', t)
                m.lp.add_row(elements, c1, -1.0, c2, 'E', self.active_bid)
            else:
                c1 = m.lp.get_unique_var(f'_Bid_lim_lo_{period}', t)
                c2 = m.lp.get_unique_var(f'_Bid_lim_hi_{period}', t)
                m.lp.add_row(elements, c1, -1.0, c2, -1.0, c3, 'E', 0)
            m.lp.add_row(c1, 'L', self.band)
            m.lp.add_row(c2, 'L', self.band)
            # add a small cost to slightly favour centre of bid
            m.add_cost((0.1, c1))
            m.add_cost((0.1, c2))
            if t <= lock_time:
                index = self.bid_offer['period'].index(period)
                lock_mw = self.bid_offer['setpoint'][index]
                m.lp.add_row(c3, 'E', lock_mw)
            else:  # if outside lock to allow changes
                if self.min is not None:
                    m.lp.add_row(c3, 'G', self.min)
                if self.max is not None:
                    m.lp.add_row(c3, 'L', self.max)


class BidFixed(Constraint):
    """WITS bid MW fixed between set_time and set_time + window."""

    def __init__(self, **kwargs):
        self.name = ''
        self.cost = None
        self.states = []
        self.outage = {}
        self.dispatch = 0
        self.bid_offer = {}
        self.window = 3720
        super().__init__(**kwargs)

    def create_lp(self, m: HydraulicModel):
        dperiod = bid_period(m.set_time)
        logging.info(f"BidFixed {self.name} period {dperiod} dispatch {self.dispatch}")
        for t in m.times:
            if t < m.set_time or t > m.set_time + self.window:
                continue
            period = bid_period(t)
            index = next(i for i, v in enumerate(self.outage['times'])
                         if t >= v)
            setpoint = self.outage['setpoint'][index]
            elements = [m.model[x].power_name(t) for x in self.elements]
            c3 = f'Gen__BidFixed__{period}'
            if self.states[setpoint] == 0:
                m.lp.add_row(elements, 'E', 0)
                m.lp.add_row(c3, 'E', 0)
                continue
            elif self.states[setpoint] == 'OFF':
                m.lp.add_row(c3, 'E', 0)
                continue
            bi = self.bid_offer['period'].index(period)
            lock_mw = self.bid_offer['setpoint'][bi]
            if period == dperiod:
                lock_mw = self.dispatch
            logging.info(f"BidFixed {self.name} period {period} lock_mw {lock_mw}")
            if self.cost is None:
                m.lp.add_row(elements, 'E', lock_mw)
                m.lp.add_row(c3, 'E', lock_mw)
                continue
            sp = m.lp.get_unique_var(f'_BidFixed_sp_{period}', t)
            sn = m.lp.get_unique_var(f'_BidFixed_sn_{period}', t)
            m.lp.add_limit(sp, 'LO', 0)
            m.lp.add_limit(sn, 'LO', 0)
            m.lp.add_row(elements, -1.0, sp, 1.0, sn, 'E', lock_mw)
            m.add_cost((self.cost, sp))
            m.add_cost((self.cost, sn))


class Match(Constraint):
    """State selection for generator modes in a station."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.states = []
        self.outage = {}
        self.state1 = None
        self.state2 = None
        super().__init__(**kwargs)
        pass

    def create_lp(self, m: HydraulicModel):
        # TODO need a condition for when generators are not free
        if self.state1 != FREE or self.state2 != FREE:
            return
        for t in m.times:
            if t < m.set_time:
                continue
            index = 0
            for i, v in enumerate(self.outage['times']):
                if t >= v:
                    index = i
                else:
                    break
            setpoint = self.outage['setpoint'][index]
            for actions in self.states[setpoint]:
                e1, eq, e2 = actions
                if type(e1) == str:
                    e1 = m.model[e1].power_name(t)
                else:
                    exit(f"{self.name} {self.states[setpoint]} invalid")
                if type(e2) == str:
                    e2 = [-1.0, m.model[e2].power_name(t)]
                    m.lp.add_row(e1, e2, eq, 0.0)
                else:
                    m.lp.add_row(e1, eq, e2)
            g1 = self.elements[0]
            g1_power = m.model[g1].power_name(t)
            g1_off = m.model[g1].off_bv_name(t)
            g1_running = m.model[g1].running_bv_name(t)
            g2 = self.elements[1]
            g2_power = m.model[g2].power_name(t)
            g2_off = m.model[g2].off_bv_name(t)
            g2_running = m.model[g2].running_bv_name(t)
            m.lp.add_row(g1_running, g1_off, 'E', 1)
            m.lp.add_limit(g1_off, 'BV', None)
            m.lp.add_row(g2_running, g2_off, 'E', 1)
            m.lp.add_limit(g2_off, 'BV', None)
            # G1 < G2 unless G2 is off
            m.lp.add_row(g1_power, -1, g2_power, -100, g2_off, 'L', 0)
            # G2 < G1 unless G1 is off
            m.lp.add_row(g2_power, -1, g1_power, -100, g1_off, 'L', 0)


class Relation(Constraint):
    """Relationships between variables, MAYBE."""

    # TODO needs a LOT of work to clean this hack item up
    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.operator = None
        self.constant = None
        super().__init__(**kwargs)

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            if t < m.set_time:
                continue
            if self.operator == 'greater':
                if self.constant is None:
                    m.lp.add_row(
                        m.model[self.elements[0]].default_name(t),
                        -1, m.model[self.elements[1]].default_name(t),
                        'G', 0
                    )
                else:
                    m.lp.add_row(
                        m.model[self.elements[0]].default_name(t),
                        m.model[self.elements[1]].default_name(t),
                        'G', self.constant
                    )
            if self.operator == 'less':
                if self.constant is None:
                    m.lp.add_row(
                        m.model[self.elements[0]].default_name(t),
                        -1, m.model[self.elements[1]].default_name(t),
                        'L', 0
                    )
                else:
                    m.lp.add_row(
                        m.model[self.elements[0]].default_name(t),
                        m.model[self.elements[1]].default_name(t),
                        'L', self.constant
                    )
        pass


class DeltaCost(Constraint):
    """Difference between two slack variables."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        super().__init__(**kwargs)

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            c1 = m.lp.get_unique_var('Delta', t)
            c2 = m.lp.get_unique_var('Delta', t)
            m.lp.add_row(
                m.model[self.elements[0]].default_name(t),
                -1, m.model[self.elements[1]].default_name(t),
                c1, -1.0, c2,
                'E', 0
            )
            m.add_cost((self.cost, c1))
            m.add_cost((self.cost, c2))
        pass


class ChangeCost(Constraint):
    """Cost to move."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.element = None
        super().__init__(**kwargs)

    def create_lp(self, m: HydraulicModel):
        last_time = 0
        for t in m.times:
            if t < m.set_time:
                last_time = t
                continue
            c1 = m.lp.get_unique_var('Change', t)
            c2 = m.lp.get_unique_var('Change', t)
            m.lp.add_row(
                m.model[self.element].default_name(t),
                -1, m.model[self.element].default_name(last_time),
                c1, -1.0, c2,
                'E', 0.0
            )
            m.add_cost((self.cost, c1))
            m.add_cost((self.cost, c2))
            last_time = t
        pass


class StepCost(Constraint):
    """Cost to move larger than a step limit."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.incost = 0.001
        self.outcost = 1.0
        self.band = 5.0
        super().__init__(**kwargs)

    def create_lp(self, m: HydraulicModel):
        last_time = 0
        for t in m.times:
            # accept bigger steps if they have come from Transpower
            # < m.set_time would block this
            if t <= m.set_time:
                last_time = t
                continue
            c1 = m.lp.get_unique_var('Step', t)
            c2 = m.lp.get_unique_var('Step', t)
            c3 = m.lp.get_unique_var('Step', t)
            c4 = m.lp.get_unique_var('Step', t)
            elements = [
                m.model[x].default_name(t) for x in self.elements
            ]
            last_elements = [
                m.model[x].default_name(last_time) for x in self.elements
            ]
            neg_elements = [x for y in last_elements for x in (-1.0, y)]
            m.lp.add_row(
                elements,
                neg_elements,
                c1, -1.0, c2,
                c3, -1.0, c4,
                'E', 0.0
            )
            m.lp.add_row(c1, 'L', self.band)
            m.lp.add_row(c2, 'L', self.band)
            m.add_cost((self.incost, c1))
            m.add_cost((self.incost, c2))
            m.add_cost((self.outcost, c3))
            m.add_cost((self.outcost, c4))
            last_time = t
        pass


class RevenueProfile(Constraint):
    """Cannot recall."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.generation = ''
        self.min_price = 0.0
        super().__init__(**kwargs)
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a flow time_series.')

    def create_lp(self, m: HydraulicModel):
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a flow time_series.')
        for t in m.times:
            if t < m.set_time:
                continue
            # local_time = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))
            spot_price = self.time_series.get(t)
            if t == m.set_time:
                spot_price = sum(
                    self.time_series.get(t - 300 * i) for i in range(6)) / 6
            if spot_price < self.min_price:
                spot_price = 0.0
            # logging.warning(f"{local_time} {spot_price}")
            if t < m.set_time:
                continue
            # elements = [
            #     m.model[x].default_name(t) for x in self.elements
            # ]
            c1 = self.revenue_name(t)
            gn = m.model[self.generation].power_name(t)
            # m.lp.add_row(elements, -1.0, c1, 'E', 0)
            m.lp.add_row(spot_price, gn, -2.0, c1, 'E', 0)  # $/MWh for 30 minutes
            m.add_cost((-self.cost, c1))
        pass


class LimitProfile(Constraint):
    """Limit profile sets a target level minimum or maximum."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.measurement = None
        self.timeofday = []
        super().__init__(**kwargs)
        self._tod_xs, self._tod_ys = tod_to_xs_ys(self.timeofday)

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            if t < m.set_time:
                continue
            sec_into_day = day_seconds(t)
            ylim = interp_step(sec_into_day, self._tod_xs, self._tod_ys)
            elm = []
            for e in self.elements:
                if self.measurement == 'flow':
                    elm.append(m.model[e].flow_name(t))
                elif self.measurement == 'power':
                    elm.append(m.model[e].power_name(t))
                else:
                    logging.critical(f"no measurement for {e}")
            if self.min:
                m.lp.add_row(elm, 'G', ylim)
            elif self.max:
                m.lp.add_row(elm, 'L', ylim)
        pass


class TimeProfile(Constraint):
    """
    Set a target based on time of day and interpolated values.

    Set step=True for stepwise interpolation.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.step = False
        self.timeofday = []
        super().__init__(**kwargs)
        self._tod_xs, self._tod_ys = tod_to_xs_ys(self.timeofday)

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            if t < m.set_time:
                continue
            sec_into_day = day_seconds(t)
            if self.step:
                self.setpoint = interp_step(sec_into_day, self._tod_xs,
                                            self._tod_ys)
            else:
                self.setpoint = interp(sec_into_day, self._tod_xs,
                                       self._tod_ys)
            self.add_limit_costs(m, t)


class Add(Constraint):
    """Add multiple elements into a single element. Add limits."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.defaultname = None
        super().__init__(**kwargs)

    def default_name(self, time):
        if self.defaultname is None:
            return super().default_name(time)
        elif self.defaultname == 'power':
            return super().power_name(time)
        elif self.defaultname == 'flow':
            return super().flow_name(time)
        else:
            raise ValueError(f"{self.name} {self.defaultname} not implemented")

    def create_lp(self, m: HydraulicModel):
        for t in m.times:
            elements = [
                m.model[x].default_name(t) for x in self.elements
            ]
            m.lp.add_row(elements, -1.0, self.default_name(t), 'E', 0)
            if t >= m.set_time:
                self.add_limit_costs(m, t)


class Accumulator(Constraint):
    """
    Cost to miss an accumulated target, summed in a single row.

    Sums element default_name * dt / 3600 from start_time to end_time, so
    a MW element gives MWh. setpoint is the accumulated value for 1 hour
    and is scaled by the hours from start_time to end_time. Shortfall and
    surplus against it are both charged at cost.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.element: str = ''
        self.setpoint = 0.0
        super().__init__(**kwargs)
        if not self.element:
            raise ValueError(f'{self.name} must have an element.')
        if not self.setpoint:
            raise ValueError(f'{self.name} must have a non-zero setpoint.')

    def default_name(self, time):
        return f"{self.name}__Acc__{time}"

    def create_lp(self, m: HydraulicModel):
        element = m.model[self.element]
        total = []
        for t_prior, t in zip(m.times, m.times[1:]):
            total.append((t - t_prior) / 3600)
            total.append(element.default_name(t_prior))
        hours = (m.end_time - m.start_time) / 3600
        c1 = self.default_name(m.times[-1])
        c2 = f'{c1}__Neg'
        m.lp.add_row(total, c1, -1.0, c2, 'E', self.setpoint * hours)
        m.add_cost((self.cost, c1))
        m.add_cost((self.cost, c2))


class EndState(Constraint):
    """Final state of the model."""

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.states = []
        super().__init__(**kwargs)

    def create_lp(self, m: HydraulicModel):
        t = m.times[-1]        
        for action in self.states:
            cost = action.pop()
            rhs = action.pop()
            eq = action.pop()
            c1 = m.lp.get_unique_var(self.name, t)
            c2 = m.lp.get_unique_var(self.name, t)
            lhs = [f"{x}{t}" for x in action]
            m.lp.add_row(lhs, c1, -1.0, c2, eq, rhs)
            m.add_cost((cost, c1))
            m.add_cost((cost, c2))


class Forecast(Constraint):
    """
    Price forecast selects soft targets by threshold band.

    costs is one longer than thresholds. Each entry is an item or a list of
    items [element, E | G | L | Average, target, cost]. Average targets the
    time weighted mean over the intervals that selected the entry.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.thresholds = []
        super().__init__(**kwargs)
        if self.time_series is None:
            raise ValueError(f'{self.name} must have a price time_series.')
        if self.thresholds != sorted(self.thresholds):
            raise ValueError(f'{self.name} thresholds must be ascending.')
        if len(self.costs) != len(self.thresholds) + 1:
            raise ValueError(
                f'{self.name} costs must be one longer than thresholds.')
        self.items = [x if isinstance(x[0], list) else [x]
                      for x in self.costs]

    def validation_check(self, m: HydraulicModel):
        for items in self.items:
            for element, eq, target, cost in items:
                if element not in m.model:
                    raise ValueError(f'{self.name} {element} not in model.')
                if eq not in ('E', 'G', 'L', 'Average'):
                    raise ValueError(f'{self.name} invalid eq {eq}.')

    def add_soft(self, m: HydraulicModel, t: int, lhs, eq, rhs, cost):
        c1 = m.lp.get_unique_var(self.name, t)
        c2 = m.lp.get_unique_var(self.name, t)
        m.lp.add_row(lhs, c1, -1.0, c2, eq, rhs)
        m.add_cost((cost, c1))
        m.add_cost((cost, c2))

    def create_lp(self, m: HydraulicModel):
        averages = {}
        for t, t_next in zip(m.times, m.times[1:] + [None]):
            if t < m.set_time:
                continue
            index = bisect.bisect_right(self.thresholds,
                                        self.time_series.get(t))
            for k, (element, eq, target, cost) in enumerate(self.items[index]):
                x = m.model[element].default_name(t)
                if eq != 'Average':
                    self.add_soft(m, t, x, eq, target, cost)
                elif t_next is not None:
                    avg = averages.setdefault((index, k), [target, cost, []])
                    avg[2] += [(t_next - t) / 3600, x]
        for target, cost, total in averages.values():
            self.add_soft(m, m.times[-1], total, 'E',
                          target * sum(total[0::2]), cost)


class Average(Constraint):
    """
    Cost proportional to the mean of element differing from setpoint.

    The mean is time weighted from set_time to end_time. Shortfall and
    surplus are both charged at cost per unit of difference.
    """

    def __init__(self, **kwargs):
        """Inherits from Constraint."""
        self.name = ''
        self.cost = 1.0
        self.element: str = ''
        super().__init__(**kwargs)
        if not self.element:
            raise ValueError(f'{self.name} must have an element.')
        if self.setpoint is None:
            raise ValueError(f'{self.name} must have a setpoint.')

    def default_name(self, time):
        return f"{self.name}__Avg__{time}"

    def create_lp(self, m: HydraulicModel):
        element = m.model[self.element]
        total = []
        for t, t_next in zip(m.times, m.times[1:]):
            if t < m.set_time:
                continue
            total += [(t_next - t) / 3600, element.default_name(t)]
        t = m.times[-1]
        mean = self.default_name(t)
        c1 = m.lp.get_unique_var(self.name, t)
        c2 = m.lp.get_unique_var(self.name, t)
        m.lp.add_row(total, -sum(total[0::2]), mean, 'E', 0.0)
        m.lp.add_row(mean, c1, -1.0, c2, 'E', self.setpoint)
        m.add_cost((self.cost, c1))
        m.add_cost((self.cost, c2))
