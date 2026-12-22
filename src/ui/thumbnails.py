"""Small SVG previews of a chart and of the data model, made from the record alone."""

import base64
import struct
from datetime import datetime
from html import escape

_DTYPES = {"f8": "d", "f4": "f", "i1": "b", "i2": "h", "i4": "i", "i8": "q",
           "u1": "B", "u2": "H", "u4": "I", "u8": "Q"}
_LINES = ("var(--blue,#60a5fa)", "var(--accent,#ff4b4b)", "var(--green,#75d99a)", "#f5b84b")
_DIMENSION, _FACT = "var(--blue,#60a5fa)", "#2dd4bf"
_GRID = "var(--border,#8b93a7)"
_MAX_POINTS = 400


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value \
        and value not in (float("inf"), float("-inf"))


def _decode(values):
    """Plain lists stay as they are; Plotly's {dtype, bdata, shape} becomes a list (nested for 2-D)."""
    if isinstance(values, dict) and "bdata" in values:
        raw = base64.b64decode(values["bdata"])
        code = _DTYPES[values["dtype"]]
        flat = list(struct.unpack(f"<{len(raw) // struct.calcsize(code)}{code}", raw))
        shape = values.get("shape")
        if shape:
            columns = int(str(shape).split(",")[-1])
            if columns > 0 and "," in str(shape):
                return [flat[i:i + columns] for i in range(0, len(flat), columns)]
        return flat
    if isinstance(values, (list, tuple)):
        return [_decode(v) if isinstance(v, (dict, list, tuple)) else v for v in values]
    return values


def _series(values):
    decoded = _decode(values)
    return decoded if isinstance(decoded, list) else []


def _position(values):
    """Positions along an axis: numbers as they are, dates by time, anything else by order."""
    if values and all(_number(v) for v in values if v is not None) and any(_number(v) for v in values):
        return [float(v) if _number(v) else None for v in values]
    try:
        return [datetime.fromisoformat(str(v)).timestamp() if v is not None else None for v in values]
    except ValueError:
        return [float(i) for i in range(len(values))]


def _scale(values, low, high, lo=None, hi=None):
    known = [v for v in values if _number(v)]
    if not known:
        return [None] * len(values)
    lo = min(known) if lo is None else lo
    hi = max(known) if hi is None else hi
    span = (hi - lo) or 1
    return [low + (high - low) * ((v - lo) / span) if _number(v) else None for v in values]


def _thin(values):
    step = max(1, len(values) // _MAX_POINTS)
    return values[::step]


def _frame(body):
    return f'<svg viewBox="0 0 100 60" aria-hidden="true">{body}</svg>'


def _generic():
    axes = (f'<path d="M6 6 V54 H94" fill="none" style="stroke:{_GRID}" stroke-width="1"/>'
            '<path d="M10 44 L30 30 L48 36 L70 16 L90 22" fill="none" '
            'style="stroke:var(--muted,#8b93a7)" stroke-width="2" stroke-linejoin="round"/>')
    return _frame(axes)


def _xy(trace):
    ys = _series(trace.get("y"))
    xs = _series(trace.get("x"))
    if not xs:
        xs = list(range(len(ys)))
    count = min(len(xs), len(ys))
    return xs[:count], ys[:count]


def _scatter(traces):
    pairs = []
    for trace in traces:
        xs, ys = _xy(trace)
        # Plotly's default: lines and markers up to 20 points, lines beyond
        mode = str(trace.get("mode") or ("lines+markers" if len(ys) < 20 else "lines"))
        size = _decode((trace.get("marker") or {}).get("size"))
        sizes = size[:len(ys)] if isinstance(size, list) and len(size) >= len(ys) else None
        pairs.append((_position(xs), ys, "lines" in mode or "markers" not in mode, "markers" in mode, sizes))
    pooled = [v for _, ys, _, _, _ in pairs for v in ys if _number(v)]
    if not pooled:
        raise ValueError("no values")
    lo, hi = min(pooled), max(pooled)
    all_x = [v for xs, _, _, _, _ in pairs for v in xs if v is not None]
    xlo, xhi = min(all_x), max(all_x)
    body = ""
    for index, (xs, ys, lines, markers, sizes) in enumerate(pairs[:len(_LINES)]):
        colour = _LINES[index]
        base = max(0.7, min(2.0, 2.0 * (60 / max(len(ys), 1)) ** 0.5))  # many points get smaller ones
        radii = _scale(_thin(sizes), base * 0.5, base * 1.75) if sizes else [base] * len(_thin(ys))  # sizes followed, as on the map
        points = [(x, y, r if r is not None else base) for x, y, r in
                  zip(_scale(_thin(xs), 6, 94, xlo, xhi), _scale(_thin(ys), 54, 6, lo, hi), radii)
                  if x is not None and y is not None]
        if lines and len(points) > 1:
            body += (f'<polyline fill="none" style="stroke:{colour}" stroke-width="2" stroke-linejoin="round" '
                     'points="' + " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in points) + '"/>')
        # dots are too heavy at this size: a line with markers is drawn as a line
        if (markers and not lines) or len(points) == 1:
            body += "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" style="fill:{colour}"/>' for x, y, r in points)
    return body


def _bars(traces, reverse=False):
    horizontal = str(traces[0].get("orientation")) == "h"
    series = []
    for trace in traces:
        values = _series(trace.get("x" if horizontal else "y"))
        series.append([v if _number(v) else None for v in values])
    pooled = [v for s in series for v in s if v is not None]
    if not pooled:
        raise ValueError("no values")
    top = max(max(pooled), 0)
    bottom = min(min(pooled), 0)
    count = min(max(len(s) for s in series), 24)
    group = len(series[:len(_LINES)])
    body = ""
    for position in range(count):
        for index, values in enumerate(series[:group]):
            if position >= len(values) or values[position] is None:
                continue
            value = values[position]
            zero, end = _scale([0, value], 6, 94, bottom, top)
            slot = 88 / count
            thickness = max(slot * 0.8 / group, 0.8)
            offset = (position + 0.1) * slot + index * thickness
            colour = _LINES[index]
            if horizontal:
                # Plotly draws the first category at the bottom unless the y axis is reversed
                drawn = offset if reverse else 88 - offset - thickness
                body += (f'<rect x="{min(zero, end):.1f}" y="{6 + drawn * 48 / 88:.1f}" '
                         f'width="{abs(end - zero):.1f}" height="{max(thickness * 48 / 88, 0.8):.1f}" '
                         f'style="fill:{colour}"/>')
            else:
                z, e = _scale([0, value], 54, 6, bottom, top)
                body += (f'<rect x="{6 + offset:.1f}" y="{min(z, e):.1f}" width="{thickness:.1f}" '
                         f'height="{max(abs(z - e), 0.8):.1f}" style="fill:{colour}"/>')
    return body


def _heatmap(trace, reverse=False):
    rows = [_decode(r) if not isinstance(r, list) else r for r in _series(trace.get("z"))]
    rows = [r for r in rows if isinstance(r, list)][:20]
    columns = max((len(r) for r in rows), default=0)
    cells = [v for r in rows for v in r if _number(v)]
    if not cells or not columns:
        raise ValueError("no cells")
    columns = min(columns, 30)
    lo, hi = min(cells), max(cells)
    width, height = 92 / columns, 52 / len(rows)
    body = ""
    for r, row in enumerate(rows):
        for c, value in enumerate(row[:columns]):
            if _number(value):
                heat = (value - lo) / ((hi - lo) or 1)
                body += (f'<rect x="{4 + c * width:.1f}" y="{4 + (r if reverse else len(rows) - 1 - r) * height:.1f}" width="{max(width - 1, 0.5):.1f}" '
                         f'height="{max(height - 1, 0.5):.1f}" rx="1" fill="hsl({215 - 200 * heat:.0f} 75% 58%)"/>')
    return body


def _map(traces):
    """All traces on one shared scale, so groups keep their places relative to each other."""
    points = []
    for trace in traces:
        lat, lon = _series(trace.get("lat")), _series(trace.get("lon"))
        count = min(len(lat), len(lon))
        marker = trace.get("marker") or {}
        size, colour = _decode(marker.get("size", 8)), _decode(marker.get("color", 0))
        sizes = size[:count] if isinstance(size, list) and len(size) >= count else [None] * count
        heats = colour[:count] if isinstance(colour, list) and len(colour) >= count else [None] * count
        points += list(zip(lon[:count], lat[:count], sizes, heats))
    points = points[::max(1, len(points) // _MAX_POINTS)]
    xs = _scale([p[0] for p in points], 9, 91)
    ys = _scale([p[1] for p in points], 51, 9)
    radii = _scale([p[2] for p in points], 2.5, 7)
    heats = _scale([p[3] for p in points], 0, 1)
    body = ""
    for x, y, r, c in zip(xs, ys, radii, heats):
        if x is not None and y is not None:
            body += (f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{(r if r is not None else 4):.1f}" '
                     f'fill="hsl({210 - 190 * (c if c is not None else 0.5):.0f} 80% 60%)" fill-opacity=".75"/>')
    if not body:
        raise ValueError("no points")
    return body


def chart_thumbnail(figure: dict) -> str:
    """An SVG (viewBox 0 0 100 60) of a Plotly figure's data; a generic chart picture if it cannot be read."""
    try:
        traces = [t for t in figure.get("data", []) if isinstance(t, dict)]
        kind = str(traces[0].get("type", "scatter"))
        reverse = ((figure.get("layout") or {}).get("yaxis") or {}).get("autorange") == "reversed"
        same = [t for t in traces if str(t.get("type", "scatter")) == kind]
        if kind in ("scatter", "scattergl"):
            body = _scatter(same)
        elif kind == "bar":
            body = _bars(same, reverse)
        elif kind in ("heatmap", "contour"):
            body = _heatmap(same[0], reverse)
        elif kind in ("scattermap", "scattermapbox", "scattergeo"):
            body = _map(same)
        else:
            return _generic()
        return _frame(body) if body else _generic()
    except Exception:
        return _generic()


def _label(name):
    for prefix in ("fact_", "dim_"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.replace("_", " ")


_HEIGHT, _BOX, _GAP, _REST = 122, 28, 3, 14  # the card preview's height and a box's, in px; the rest in percent


def _box(x, y, width, name, colour):
    """A box placed by percentage across the picture; its name is cut with an ellipsis at the width it really has."""
    place = f'x="{x:.2f}%" y="{y}" width="{width:.2f}%" height="{_BOX}"'
    return (f'<g><title>{escape(name)}</title>'
            f'<rect {place} rx="4" style="fill:{colour};stroke:{colour}" fill-opacity=".22"/>'
            f'<foreignObject {place}><div title="{escape(name)}">{escape(_label(name))}</div></foreignObject></g>')


def _row(names, y, colour, widest, extra):
    """Boxes side by side across the picture, then "+N" in a narrow place; returns their SVG and the centre of each."""
    rest = _REST + _GAP if extra else 0
    width = min(widest, (100 - rest - _GAP * (len(names) - 1)) / max(len(names), 1))
    gap = (100 - rest - width * len(names)) / max(len(names) - 1, 1)
    start = (100 - rest - width) / 2 if len(names) == 1 else 0
    body, centres = "", {}
    for index, name in enumerate(names):
        x = start + index * (width + gap)
        body += _box(x, y, width, name, colour)
        centres[name] = x + width / 2
    if extra:
        body += (f'<foreignObject x="{100 - _REST}%" y="{y}" width="{_REST}%" height="{_BOX}">'
                 f'<div class="more">+{extra}</div></foreignObject>')
    return body, centres


def model_thumbnail(target: dict) -> str:
    """An SVG of the model: dimensions on top, facts below, joined by the declared dimension links."""
    dimensions = [d.get("name", "") for d in target.get("dimensions", []) if d.get("name")]
    facts = target.get("facts", [])
    fact_names = [f.get("name", "") for f in facts if f.get("name")]
    if not dimensions and not fact_names:
        return ""
    shown_dimensions, shown_facts = dimensions[:4], fact_names[:3]
    below = _HEIGHT - _BOX - 1
    top, top_x = _row(shown_dimensions, 1, _DIMENSION, 60, len(dimensions) - len(shown_dimensions))
    bottom, bottom_x = _row(shown_facts, below, _FACT, 80, len(fact_names) - len(shown_facts))
    lines = ""
    for fact in facts:
        for link in fact.get("dimension_links", []):
            a, b = bottom_x.get(fact.get("name")), top_x.get(link.get("dimension_model"))
            if a is not None and b is not None:
                lines += f'<line x1="{a:.2f}%" y1="{below}" x2="{b:.2f}%" y2="{_BOX + 1}"/>'
    return (f'<svg class="dm" height="{_HEIGHT}" aria-hidden="true">'
            f'<g style="stroke:var(--muted,#8b93a7)">{lines}</g>{top}{bottom}</svg>')
