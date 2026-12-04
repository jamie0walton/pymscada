from datetime import datetime, timedelta
from math import ceil
from pathlib import Path
from string import ascii_lowercase
import struct
import zlib
import pymscada.graph_constants as gc


def write_png_chunk(file, chunk_type, data):
    file.write(struct.pack(">I", len(data)))
    file.write(chunk_type)
    file.write(data)
    file.write(struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF))


def save_png(path, width, height, pixels):
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for red, green, blue in pixels[y * width:(y + 1) * width]:
            rows.extend((red, green, blue))

    with Path(path).open("wb") as file:
        file.write(b"\x89PNG\r\n\x1a\n")
        write_png_chunk(
            file,
            b"IHDR",
            struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0),
        )
        write_png_chunk(file, b"IDAT", zlib.compress(rows))
        write_png_chunk(file, b"IEND", b"")


def glyph_rows(character):
    """Pixel row patterns of a character, descender rows last."""
    rows = gc.FONT.get(character, gc.FONT["?"]).split("/")
    if character in gc.FONT_DESCEND:
        rows += gc.FONT_DESCEND[character].split("/")
    return rows


def parse_interval(text):
    """Turn "30min", "30 min" or "30 minutes" into a timedelta."""
    text = str(text).strip().lower()
    number = text.rstrip(ascii_lowercase)
    unit = gc.TIME_UNITS.get(text[len(number):])
    try:
        count = float(number)
    except ValueError:
        count = 0
    if unit is None or count <= 0:
        raise ValueError(f"Unsupported time interval: {text!r}")
    return timedelta(seconds=count * unit)


def even_fractions(count):
    """Fractions 0..1 splitting an extent into `count` equal divisions."""
    return [i / count for i in range(count + 1)]


def y_fractions(divisions, axes):
    """Gridline fractions for an int or a series of values on axes[0]."""
    if isinstance(divisions, int):
        return even_fractions(divisions)
    primary = axes[0]
    fractions = [primary.fraction(v) for v in divisions]
    if not all(0 <= f <= 1 for f in fractions):
        raise ValueError(
            f"Y divisions must lie within axis {primary.name!r} "
            f"range {primary.low} to {primary.high}"
        )
    return fractions


def time_ticks(start, end, divisions):
    """(fraction, datetime) gridlines between start and end.

    An int gives equal divisions; a timedelta puts a tick at every multiple
    counted from midnight of the start day.
    """
    span = (end - start).total_seconds() or 1
    if isinstance(divisions, int):
        return [(f, start + (end - start) * f) for f in even_fractions(divisions)]
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    tick = midnight + ceil((start - midnight) / divisions) * divisions
    ticks = []
    while tick <= end:
        ticks.append(((tick - start).total_seconds() / span, tick))
        tick += divisions
    return ticks


class Box:
    """Rectangle in pixel coordinates; right and bottom are exclusive.

    bottom_line is an optional colour for a darker line along that edge
    inside the box. left_line and right_line are optional lists of colours
    that share the edge in equal portions from top to bottom.
    """

    def __init__(
        self, left=0, top=0, right=0, bottom=0, background=gc.WHITE
    ):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom
        self.background = background
        self.left_line: list[tuple[int, int, int]] | None = None
        self.right_line: list[tuple[int, int, int]] | None = None
        self.bottom_line: tuple[int, int, int] | None = None

    @property
    def width(self):
        return self.right - self.left

    @property
    def height(self):
        return self.bottom - self.top


class LegendBox(Box):
    def __init__(self, background=gc.WHITE):
        super().__init__(background=background)
        self.entries = []


class GraphCanvas:
    """Pixel canvas and the sole owner of the Cartesian layout.

    Boxes keep their edges until `layout()` is called again:
      title_box    margin below the top
      lhs_y_boxes  from the left edge, then abutting the prior lhs box
      rhs_y_boxes  from the right edge, then abutting the prior rhs box
      x_box        margin above the bottom
      graph_box    abuts the y boxes, else a margin from the sides; margin
                   from the title and x boxes
    """

    def __init__(
        self, width, height, background=gc.WHITE, margin=gc.MARGIN,
        box_background=gc.WHITE,
    ):
        self.width = width
        self.height = height
        self.pixels = [background] * (width * height)
        self.margin = margin
        self.box_background = box_background
        self.x_fractions = even_fractions(gc.GRID_DIVISIONS)
        self.y_fractions = even_fractions(gc.GRID_DIVISIONS)
        self.grid_colour = gc.GRID_COLOUR
        self.graph_box = Box(background=box_background)
        self.legend_boxes = []
        self.legend_entries = []
        self.layout()

    def layout(
        self, title_height=0, x_height=0, lhs_widths=(), rhs_widths=(),
        legend_rows=(),
    ):
        """Recalculate every box edge from the requested sizes."""
        m = self.margin
        bg = self.box_background
        inner_left, inner_right = m, self.width - m

        self.title_box = Box(
            inner_left, m, inner_right, m + title_height, bg
        )
        self.legend_boxes = []
        legend_bottom = self.height - m
        for entries, _ in reversed(legend_rows):
            legend = LegendBox(bg)
            legend.left, legend.right = inner_left, inner_right
            legend.bottom = legend_bottom
            legend.top = legend.bottom - gc.TEXT_HEIGHT
            legend.entries = entries
            self.legend_boxes.insert(0, legend)
            legend_bottom = legend.top - m
        x_bottom = legend_bottom
        self.x_box = Box(
            inner_left, x_bottom - x_height, inner_right, x_bottom, bg
        )
        top = self.title_box.bottom + m
        bottom = self.x_box.top - m

        # Y labels are centred on the gridlines, so the y boxes reach past
        # the graph box by half a line of text and may overlap title/x boxes.
        box_top = top - gc.LABEL_HALF_HEIGHT
        box_bottom = bottom + gc.LABEL_HALF_HEIGHT

        self.lhs_y_boxes = []
        left = 0 if lhs_widths else m
        for width in lhs_widths:
            self.lhs_y_boxes.append(
                Box(left, box_top, left + width, box_bottom, bg)
            )
            left += width

        self.rhs_y_boxes = []
        right = self.width if rhs_widths else self.width - m
        for width in rhs_widths:
            self.rhs_y_boxes.append(
                Box(right - width, box_top, right, box_bottom, bg)
            )
            right -= width

        # The graph box persists so its edge lines survive a new layout.
        box = self.graph_box
        box.left, box.top, box.right, box.bottom = left, top, right, bottom

    @property
    def boxes(self):
        return [
            self.title_box,
            *self.lhs_y_boxes,
            *self.rhs_y_boxes,
            self.x_box,
            *self.legend_boxes,
            self.graph_box,
        ]

    def fill_boxes(self):
        for box in self.boxes:
            for y in range(box.top, box.bottom):
                for x in range(box.left, box.right):
                    self.set_pixel(x, y, box.background)

    @property
    def left_grid(self):
        return self.graph_box.left

    @property
    def right_grid(self):
        return self.graph_box.right - 1

    @property
    def top_grid(self):
        return self.graph_box.top

    @property
    def bottom_grid(self):
        return self.graph_box.bottom - 1

    def grid_x_at(self, fraction):
        """Pixel x for a fraction (0..1) across the grid."""
        return self.left_grid + round(
            fraction * (self.right_grid - self.left_grid)
        )

    def grid_y_at(self, fraction):
        """Pixel y for a fraction (0..1) up the grid."""
        return self.bottom_grid - round(
            fraction * (self.bottom_grid - self.top_grid)
        )

    def draw_box_lines(self):
        """Draw every box's darker edge lines, where set."""
        for box in self.boxes:
            top, bottom = box.top, box.bottom - 1
            left, right = box.left, box.right - 1
            if box.left_line:
                self.draw_portions(left, top, bottom, box.left_line)
            if box.right_line:
                self.draw_portions(right, top, bottom, box.right_line)
            if box.bottom_line:
                self.draw_line(left, bottom, right, bottom, box.bottom_line)

    def draw_portions(self, x, top, bottom, colours):
        """Draw a vertical line split into equal portions of each colour."""
        rows = bottom - top + 1
        count = len(colours)
        for i, colour in enumerate(colours):
            self.draw_line(
                x, top + rows * i // count,
                x, top + rows * (i + 1) // count - 1, colour,
            )

    def draw_grid(self):
        """Draw the single set of vertical and horizontal gridlines."""
        for fraction in self.x_fractions:
            x = self.grid_x_at(fraction)
            self.draw_line(
                x, self.top_grid, x, self.bottom_grid, self.grid_colour
            )
        for fraction in self.y_fractions:
            y = self.grid_y_at(fraction)
            self.draw_line(
                self.left_grid, y, self.right_grid, y, self.grid_colour
            )

    def set_pixel(self, x, y, colour):
        if 0 <= x < self.width and 0 <= y < self.height:
            self.pixels[y * self.width + x] = colour

    def blend_pixel(self, x, y, colour, alpha, clip=None):
        if clip is not None and not (
            clip.left <= x < clip.right and clip.top <= y < clip.bottom
        ):
            return
        if alpha >= 1:
            self.set_pixel(x, y, colour)
        elif alpha > 0 and 0 <= x < self.width and 0 <= y < self.height:
            i = y * self.width + x
            self.pixels[i] = tuple(
                round(b + (c - b) * alpha)
                for b, c in zip(self.pixels[i], colour)
            )

    @staticmethod
    def text_width(text, scale=1):
        """Pixel width of a single line of text."""
        advance = sum(
            gc.SPACE_ADVANCE if char == " " else gc.GLYPH_ADVANCE
            for char in text
        )
        return (advance - 1) * scale if text else 0

    def draw_text(
        self, x, y, text, colour=gc.BLACK, scale=1, anchor="nw"
    ):
        lines = text.split("\n")
        for line_index, line in enumerate(lines):
            line_width = self.text_width(line, scale)
            cursor_x = x
            cursor_y = y + line_index * gc.TEXT_HEIGHT * scale
            if anchor == "n":
                cursor_x -= line_width // 2
            elif anchor == "e":
                cursor_x -= line_width
                cursor_y -= gc.LABEL_HALF_HEIGHT * scale
            elif anchor == "w":
                cursor_y -= gc.LABEL_HALF_HEIGHT * scale
            elif anchor != "nw":
                raise ValueError(f"Unsupported text anchor: {anchor}")

            for character in line:
                if character == " ":
                    cursor_x += gc.SPACE_ADVANCE * scale
                    continue
                glyph = glyph_rows(character)
                for row, pattern in enumerate(glyph):
                    for column, pixel in enumerate(pattern):
                        if pixel == "1":
                            for dy in range(scale):
                                for dx in range(scale):
                                    self.set_pixel(
                                        cursor_x + column * scale + dx,
                                        cursor_y + row * scale + dy,
                                        colour,
                                    )
                cursor_x += gc.GLYPH_ADVANCE * scale

    def draw_vertical_text(self, x, y, text, colour=gc.BLACK):
        width = self.text_width(text)
        cursor_x = 0
        for character in text:
            if character == " ":
                cursor_x += gc.SPACE_ADVANCE
                continue
            glyph = glyph_rows(character)
            for row, pattern in enumerate(glyph):
                for column, pixel in enumerate(pattern):
                    if pixel == "1":
                        self.set_pixel(
                            x + row, y + width - 1 - cursor_x - column,
                            colour,
                        )
            cursor_x += gc.GLYPH_ADVANCE

    def draw_line(self, x0, y0, x1, y1, colour, clip=None, smooth=False):
        """Draw a line; with `clip` (a Box) only pixels inside it are set.

        `smooth` splits each pixel's colour with its neighbour across the
        line (Wu), so the two weights always sum to 1.
        """
        dx = abs(x1 - x0)
        dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        error = dx + dy
        major = max(dx, -dy) or 1
        while True:
            if smooth:
                # error - dx - dy is the pixel's offset from the line * major
                offset = error - dx - dy
                edge = abs(offset) / major
                side = 1 if offset > 0 else -1
                if dx < -dy:
                    self.blend_pixel(x0 + sx * side, y0, colour, edge, clip)
                else:
                    self.blend_pixel(x0, y0 - sy * side, colour, edge, clip)
                self.blend_pixel(x0, y0, colour, 1 - edge, clip)
            elif clip is None or (
                clip.left <= x0 < clip.right and clip.top <= y0 < clip.bottom
            ):
                self.set_pixel(x0, y0, colour)
            if x0 == x1 and y0 == y1:
                break
            doubled_error = 2 * error
            if doubled_error >= dy:
                error += dy
                x0 += sx
            if doubled_error <= dx:
                error += dx
                y0 += sy

    def save(self, path):
        save_png(path, self.width, self.height, self.pixels)


class Axis:
    """A value axis: its range, colour and the text that labels it.

    `fractions` are the positions (0..1 of the range) that carry a label;
    the Graph sets them from its y divisions when plotting.
    """

    def __init__(self, name, low, high, colour=gc.BLACK, dp=None):
        self.name = name
        self.low = low
        self.high = high
        self.colours = [] if colour is None else [colour]
        self.explicit = colour is not None
        self.dp = dp
        self.fractions = even_fractions(gc.GRID_DIVISIONS)

    @property
    def colour(self):
        """The first colour, used for the labels and name."""
        return self.colours[0] if self.colours else None

    @property
    def values(self):
        span = self.high - self.low
        return [self.low + span * f for f in self.fractions]

    @property
    def decimals(self):
        """Fixed `dp` if given, else the fewest places that keep every
        rounded interval within 50% of the true interval."""
        if self.dp is not None:
            return self.dp
        values = self.values
        for dp in range(gc.MAX_DP + 1):
            if all(
                abs(round(b, dp) - round(a, dp) - (b - a)) <= 0.01 * abs(b - a)
                for a, b in zip(values, values[1:])
            ):
                return dp
        return gc.MAX_DP

    @property
    def labels(self):
        dp = self.decimals
        return [f"{v:.{dp}f}" for v in self.values]

    @property
    def width(self):
        """Box width needed to hold the widest label."""
        return max(GraphCanvas.text_width(label) for label in self.labels)

    def fraction(self, value):
        return (value - self.low) / ((self.high - self.low) or 1)


class Graph:
    def __init__(
        self, width=gc.WIDTH, height=gc.HEIGHT,
        margin=gc.MARGIN, title="", box_background=gc.WHITE, smooth=False,
    ):
        self.title = title
        self.smooth = smooth
        self.canvas = GraphCanvas(
            width, height, margin=margin, box_background=box_background
        )
        self.axis_colour = gc.BLACK
        self.canvas.graph_box.bottom_line = self.axis_colour
        self.lhs_axes = []
        self.rhs_axes = []
        self.traces = []
        self.x_divisions = gc.GRID_DIVISIONS
        self.y_divisions = gc.GRID_DIVISIONS

    def set_grid(self, x=gc.GRID_DIVISIONS, y=None, colour=gc.GRID_COLOUR):
        """Set even x and y division counts (y defaults to x) and colour."""
        self.set_x_divisions(x)
        self.set_y_divisions(x if y is None else y)
        self.canvas.grid_colour = colour

    def set_y_divisions(self, divisions):
        """Set the horizontal gridlines and y labels.

        An integer gives that many equal divisions. A series, such as
        [0, 10, 50, 90, 100], gives values on the first y axis (the first
        left axis, else the first right axis); other axes are labelled at
        the same positions.
        """
        if isinstance(divisions, int):
            if divisions < 1:
                raise ValueError("Grid divisions must be positive")
        else:
            divisions = sorted(set(divisions))
            if not divisions:
                raise ValueError("Grid divisions must not be empty")
        self.y_divisions = divisions

    def set_x_divisions(self, divisions):
        """Set the vertical gridlines and time labels.

        An integer gives that many equal divisions. A string such as
        "30min", "30 min" or "30 minutes" puts a line at every multiple of
        that interval (counted from midnight), so the first line is offset
        from the start when the start is not on an interval.
        """
        if isinstance(divisions, int):
            if divisions < 1:
                raise ValueError("Grid divisions must be positive")
        else:
            divisions = parse_interval(divisions)
        self.x_divisions = divisions

    def add_y_axis(self, name, value_range, colour=None, side="lhs", dp=None):
        if side not in ("lhs", "rhs"):
            raise ValueError(f"Unsupported axis side: {side}")
        if name in self.axes:
            raise ValueError(f"Duplicate axis name: {name}")
        low, high = value_range
        axis = Axis(name, low, high, colour, dp)
        (self.lhs_axes if side == "lhs" else self.rhs_axes).append(axis)
        return axis

    @property
    def axes(self):
        return {a.name: a for a in self.lhs_axes + self.rhs_axes}

    def add_trace(
        self, series, axis, name=None, colour=None, stepped=True
    ):
        """Queue a time series, drawn against the y axis called `axis`.

        Without a colour, the next entry of COLORS is used. A stepped trace
        holds each value until the next time, then steps vertically.
        """
        series = list(series)
        if series and isinstance(series[0][0], (int, float)):
            series = [(datetime.fromtimestamp(t), v) for t, v in series]
        if not series:
            raise ValueError("Cannot plot an empty series")
        if axis not in self.axes:
            raise ValueError(f"Unknown axis: {axis}")
        if isinstance(name, tuple) and colour is None:
            colour, name = name, None
        if colour is None:
            colour = gc.COLORS[len(self.traces) % len(gc.COLORS)]
        axis_object = self.axes[axis]
        if not axis_object.explicit and colour not in axis_object.colours:
            axis_object.colours.append(colour)
        self.traces.append((series, colour, axis_object, stepped))
        if name is not None:
            self.canvas.legend_entries.append((name, colour))

    def plot(self):
        """Lay out the canvas, then draw everything that has been prepared."""
        if not self.traces:
            raise ValueError("Nothing to plot")
        canvas = self.canvas
        time_range = self.time_range()
        self.resolve_divisions(time_range)
        legend_rows = self.legend_rows()
        lhs_axes = [a for a in self.lhs_axes if a.colour is not None]
        rhs_axes = [a for a in self.rhs_axes if a.colour is not None]
        # Margin either side of the text, plus the axis line.
        pad = 2 * canvas.margin + 1
        canvas.layout(
            title_height=gc.TEXT_HEIGHT if self.title else 0,
            x_height=gc.TEXT_HEIGHT,
            lhs_widths=[a.width + pad for a in lhs_axes],
            rhs_widths=[a.width + pad for a in rhs_axes],
            legend_rows=legend_rows,
        )
        for axis, box in zip(lhs_axes, canvas.lhs_y_boxes):
            box.right_line = axis.colours
        for axis, box in zip(rhs_axes, canvas.rhs_y_boxes):
            box.left_line = axis.colours
        canvas.fill_boxes()
        canvas.draw_grid()
        canvas.draw_box_lines()
        self.draw_x_labels()
        self.draw_y_labels()
        for series, colour, axis, stepped in self.traces:
            self.draw_trace(series, colour, axis, time_range, stepped)
        self.draw_title()
        self.draw_legend(legend_rows)

    def legend_rows(self):
        line_width = gc.GLYPH_ADVANCE * 2
        available_width = self.canvas.width - 2 * self.canvas.margin
        rows = []
        entries = []
        row_width = 0
        for name, colour in self.canvas.legend_entries:
            entry_width = (
                line_width + gc.SPACE_ADVANCE
                + GraphCanvas.text_width(name)
            )
            if entries and row_width + self.canvas.margin + entry_width > available_width:
                rows.append((entries, row_width))
                entries = []
                row_width = 0
            if entries:
                row_width += self.canvas.margin
            entries.append((name, colour))
            row_width += entry_width
        if entries:
            rows.append((entries, row_width))
        return rows

    def draw_legend(self, rows):
        canvas = self.canvas
        line_width = gc.GLYPH_ADVANCE * 2
        for box, (entries, row_width) in zip(canvas.legend_boxes, rows):
            x = box.left + (box.width - row_width) // 2
            y = box.top
            for name, colour in entries:
                canvas.draw_line(
                    x, y + gc.LABEL_HALF_HEIGHT,
                    x + line_width - 1, y + gc.LABEL_HALF_HEIGHT,
                    colour,
                )
                x += line_width + gc.SPACE_ADVANCE
                canvas.draw_text(x, y, name, colour)
                x += GraphCanvas.text_width(name) + canvas.margin

    def time_range(self):
        starts = [trace[0][0][0] for trace in self.traces]
        ends = [trace[0][-1][0] for trace in self.traces]
        return min(starts), max(ends)

    def resolve_divisions(self, time_range):
        """Turn the division settings into gridline and label positions."""
        axes = self.lhs_axes + self.rhs_axes
        fractions = y_fractions(self.y_divisions, axes)
        self.canvas.y_fractions = fractions
        for axis in axes:
            axis.fractions = fractions

        self.x_ticks = time_ticks(*time_range, self.x_divisions)
        self.canvas.x_fractions = [fraction for fraction, _ in self.x_ticks]

    def draw_x_labels(self):
        canvas = self.canvas
        for fraction, tick in self.x_ticks:
            canvas.draw_text(
                canvas.grid_x_at(fraction),
                canvas.x_box.top,
                tick.strftime("%H:%M"),
                self.axis_colour,
                anchor="n",
            )

    def draw_y_labels(self):
        lhs_axes = [axis for axis in self.lhs_axes if axis.colour is not None]
        rhs_axes = [axis for axis in self.rhs_axes if axis.colour is not None]
        m = self.canvas.margin
        for axis, box in zip(lhs_axes, self.canvas.lhs_y_boxes):
            self.draw_y_axis_labels(axis, box.right - 1 - m, "e")
            self.draw_y_axis_name(axis, box, "lhs")
        for axis, box in zip(rhs_axes, self.canvas.rhs_y_boxes):
            self.draw_y_axis_labels(axis, box.left + 1 + m, "w")
            self.draw_y_axis_name(axis, box, "rhs")

    def draw_y_axis_labels(self, axis, x, anchor):
        """Draw each label inside the axis box, centred on its gridline."""
        for fraction, label in zip(axis.fractions, axis.labels):
            y = self.canvas.grid_y_at(fraction)
            self.canvas.draw_text(x, y, label, axis.colour, anchor=anchor)

    def draw_y_axis_name(self, axis, box, side):
        fractions = [0, *axis.fractions, 1]
        gaps = list(zip(fractions, fractions[1:]))
        largest_gap = max(top - bottom for bottom, top in gaps)
        tolerance = largest_gap * 1e-12
        bottom, top = next(
            gap for gap in gaps
            if largest_gap - (gap[1] - gap[0]) <= tolerance
        )
        center = self.canvas.grid_y_at((bottom + top) / 2)
        y = center - GraphCanvas.text_width(axis.name) // 2
        m = self.canvas.margin
        x = (
            box.right - m - gc.TEXT_HEIGHT
            if side == "lhs" else box.left + 1 + m
        )
        self.canvas.draw_vertical_text(x, y, axis.name, axis.colour)

    def draw_trace(self, series, colour, axis, time_range, stepped=False):
        canvas = self.canvas
        start, end = time_range
        t_span = (end - start).total_seconds() or 1
        points = [
            (
                canvas.grid_x_at((t - start).total_seconds() / t_span),
                canvas.grid_y_at(axis.fraction(v)),
            )
            for t, v in series
        ]
        for (xa, ya), (xb, yb) in zip(points, points[1:]):
            if stepped:
                canvas.draw_line(
                    xa, ya, xb, ya, colour, clip=canvas.graph_box,
                    smooth=self.smooth,
                )
                canvas.draw_line(
                    xb, ya, xb, yb, colour, clip=canvas.graph_box,
                    smooth=self.smooth,
                )
            else:
                canvas.draw_line(
                    xa, ya, xb, yb, colour, clip=canvas.graph_box,
                    smooth=self.smooth,
                )

    def draw_title(self):
        if self.title:
            box = self.canvas.title_box
            width = GraphCanvas.text_width(self.title)
            x = box.left + (box.width - width) // 2
            self.canvas.draw_text(x, box.top, self.title, self.axis_colour)

    def save(self, path):
        self.canvas.save(path)
