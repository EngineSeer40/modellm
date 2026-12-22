import base64
import json
import struct
from pathlib import Path

import pytest

from src.ui.thumbnails import chart_thumbnail, model_thumbnail


def bdata(values, code="d", dtype="f8", shape=None):
    out = {"dtype": dtype, "bdata": base64.b64encode(struct.pack(f"<{len(values)}{code}", *values)).decode()}
    if shape:
        out["shape"] = shape
    return out


def count(svg, tag):
    return svg.count(f"<{tag} ") + svg.count(f"<{tag}>")


def test_each_supported_trace_gives_its_shape():
    line = chart_thumbnail({"data": [{"type": "scatter", "mode": "lines", "x": ["2024-01-01", "2024-02-01", "2024-03-01"], "y": [1, None, 3]}]})
    assert 'viewBox="0 0 100 60"' in line and "<polyline" in line
    points = chart_thumbnail({"data": [{"type": "scatter", "mode": "markers", "x": [1, 2, "x", 4], "y": [1, 2, 3, 4]}]})
    assert count(points, "circle") == 4 and "<polyline" not in points
    vertical = chart_thumbnail({"data": [{"type": "bar", "x": ["a", "b", "c"], "y": [3, "n/a", 5]}]})
    assert count(vertical, "rect") == 2
    horizontal = chart_thumbnail({"data": [{"type": "bar", "orientation": "h", "x": [3, 5], "y": ["a", "b"]}]})
    assert count(horizontal, "rect") == 2 and 'x="6.0"' in horizontal and 'width="88.0"' in horizontal
    heat = chart_thumbnail({"data": [{"type": "heatmap", "z": [[1, 2], [3, None]]}]})
    assert count(heat, "rect") == 3
    geo = chart_thumbnail({"data": [{"type": "scattermap", "lat": [1, 2, 3], "lon": [4, 5, 6],
                                     "marker": {"size": bdata([1, 2, 3]), "color": [1, 2, 3]}}]})
    assert count(geo, "circle") == 3


def test_bdata_with_shape_is_decoded():
    svg = chart_thumbnail({"data": [{"type": "heatmap", "z": bdata([1, 2, 3, 4, 5, 6], "i", "i4", "2, 3")}]})
    assert count(svg, "rect") == 6
    line = chart_thumbnail({"data": [{"type": "scatter", "y": bdata([1, 2, 4], "h", "i2")}]})
    assert "<polyline" in line


def test_unreadable_data_gives_the_generic_picture():
    generic = chart_thumbnail({"data": [{"type": "pie", "values": [1, 2]}]})
    assert generic.startswith("<svg") and "<polyline" not in generic
    for figure in ({}, {"data": []}, {"data": [{"type": "bar", "y": ["a", None]}]},
                   {"data": [{"type": "heatmap", "z": "nope"}]}, {"data": [{"type": "scattermap", "lat": 5}]},
                   {"data": [{"type": "scatter", "y": {"dtype": "zz", "bdata": "!!"}}]}, None):
        assert chart_thumbnail(figure) == generic


def test_model_picture_links_and_overflow():
    target = {
        "dimensions": [{"name": f"dim_d{i}"} for i in range(6)],
        "facts": [{"name": "fact_in_store_sales_with_a_long_name", "dimension_links": [
                      {"dimension_model": "dim_d0"}, {"dimension_model": "dim_d5"}]},
                  {"name": "fact_b"}, {"name": "fact_c"}, {"name": "fact_d"}],
    }
    svg = model_thumbnail(target)
    assert count(svg, "line") == 1  # the d5 link is not shown: that dimension is cut
    assert ">+2<" in svg and ">+1<" in svg and ">d0<" in svg and "dim_d0" in svg
    assert ">in store sales with a long name<" in svg  # cut by the style sheet, at the width it has
    assert "<title>fact_in_store_sales_with_a_long_name</title>" in svg
    assert model_thumbnail({"dimensions": [], "facts": []}) == ""


def test_model_names_are_escaped():
    svg = model_thumbnail({"dimensions": [{"name": "dim_<script>alert(1)</script>"}], "facts": []})
    assert "<script>" not in svg and "&lt;script&gt;" in svg


@pytest.mark.parametrize("index", range(3))
def test_demo_charts_give_a_picture(index):
    path = Path(f"dist/demo/chart-{index}-0.json")
    if not path.exists():
        pytest.skip("demo not built")
    svg = chart_thumbnail(json.loads(path.read_text()))
    assert svg.startswith("<svg") and ("<circle" in svg or "<rect" in svg or "<polyline" in svg)


def test_first_row_is_at_the_bottom_unless_the_axis_is_reversed():
    def first_y(svg):
        return float(svg.split(' y="')[1].split('"')[0])
    for trace in ({"type": "heatmap", "z": [[1, 2], [3, 4]]},
                  {"type": "bar", "orientation": "h", "x": [1, 2], "y": ["a", "b"]}):
        normal = chart_thumbnail({"data": [trace]})
        reversed_axis = chart_thumbnail({"data": [trace], "layout": {"yaxis": {"autorange": "reversed"}}})
        assert first_y(normal) > first_y(reversed_axis)


def test_a_map_with_several_traces_draws_all_on_one_scale():
    svg = chart_thumbnail({"data": [{"type": "scattermap", "lat": [0, 1], "lon": [0, 1]},
                                    {"type": "scattermap", "lat": [2, 3], "lon": [2, 3]}]})
    assert count(svg, "circle") == 4 and 'cx="9.0"' in svg and 'cx="91.0"' in svg


def test_a_line_with_markers_is_drawn_as_a_line_only():
    for trace in ({"type": "scatter", "x": [1, 2, 3], "y": [1, 2, 3]},
                  {"type": "scatter", "mode": "lines+markers", "x": [1, 2, 3], "y": [1, 2, 3]}):
        svg = chart_thumbnail({"data": [trace]})
        assert "<polyline" in svg and count(svg, "circle") == 0
    long = chart_thumbnail({"data": [{"type": "scatter", "y": list(range(30))}]})
    assert "<polyline" in long and count(long, "circle") == 0


def test_markers_only_and_single_points_keep_their_dots():
    dots = chart_thumbnail({"data": [{"type": "scatter", "mode": "markers", "x": [1, 2, 3], "y": [1, 2, 3]}]})
    assert count(dots, "circle") == 3 and "<polyline" not in dots
    single = chart_thumbnail({"data": [{"type": "scatter", "mode": "lines+markers", "x": [1], "y": [1]}]})
    assert count(single, "circle") == 1


def test_many_points_get_smaller_points_and_marker_sizes_are_followed():
    def radii(svg):
        import re
        return [float(r) for r in re.findall(r'r="([\d.]+)"', svg)]
    few = chart_thumbnail({"data": [{"type": "scatter", "mode": "markers", "x": list(range(10)), "y": list(range(10))}]})
    many = chart_thumbnail({"data": [{"type": "scatter", "mode": "markers", "x": list(range(800)), "y": list(range(800))}]})
    assert max(radii(few)) == 2.0 and max(radii(many)) < 1.0
    sized = chart_thumbnail({"data": [{"type": "scatter", "mode": "markers", "x": [1, 2, 3], "y": [1, 2, 3],
                                       "marker": {"size": bdata([1, 5, 20])}}]})
    assert radii(sized)[0] < radii(sized)[1] < radii(sized)[2]
