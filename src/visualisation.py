"""Select and render supported encodings of already accepted analytical results."""

import inspect
import threading
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from pydantic import model_validator

from .core.contracts import AcceptedAnalysisResult, AnalysisSpec, PlottingPlan, ResultFilter, validate_plot_template
from .database import connect


PLOTLY_COLUMN_ARGUMENTS = {
    "x",
    "y",
    "z",
    "color",
    "size",
    "symbol",
    "text",
    "facet_row",
    "facet_col",
    "hover_name",
    "hover_data",
    "names",
    "values",
    "path",
    "ids",
    "parents",
    "lat",
    "lon",
    "locations",
    "animation_frame",
    "animation_group",
    "dimensions",
    "custom_data",
    "line_group",
    "line_dash",
    "pattern_shape",
    "base",
    "error_x",
    "error_x_minus",
    "error_y",
    "error_y_minus",
    "error_z",
    "error_z_minus",
    "a",
    "b",
    "c",
    "r",
    "theta",
    "x_start",
    "x_end",
}


PLOTLY_PRESENTATION_ARGUMENTS = {
    "orientation", "barmode", "line_shape", "markers", "points", "opacity",
    "log_x", "log_y", "width", "height", "template", "text_auto",
}

GRID_PLOTS = {"heatmap": go.Heatmap, "contour": go.Contour}
GRID_OPTIONS = {"width", "height", "template", "opacity", "colorscale", "showscale", "reversescale"}
BINNED_PLOTS = {"density_heatmap", "density_contour", "histogram"}
HOVER_ARGUMENTS = {"hover_data", "hover_name", "custom_data"}
MAX_TESTED_CELLS = 5_000_000
# Plotly is not thread-safe while building figures, and an agent may run tool calls in parallel.
PLOTLY_LOCK = threading.Lock()


class PlotValidationError(ValueError):
    """An encoding can be corrected without changing the accepted data."""


def plot_capabilities() -> dict:
    """Tell the agent which arguments this renderer actually passes to Plotly."""
    capabilities = {}
    for name in dir(px):
        function = getattr(px, name)
        if not callable(function) or name.startswith("_"):
            continue
        parameters = inspect.signature(function).parameters
        if "title" not in parameters or ("data_frame" not in parameters and name != "imshow"):
            continue
        capabilities[name] = {
            "columns": sorted(PLOTLY_COLUMN_ARGUMENTS & parameters.keys()) if name != "imshow" else [],
            "options": sorted(PLOTLY_PRESENTATION_ARGUMENTS & parameters.keys()),
        }
    for name in GRID_PLOTS:
        capabilities[name] = {"columns": ["x", "y", "z"], "options": sorted(GRID_OPTIONS)}
    return capabilities


def plot_descriptions() -> dict[str, str]:
    """Selection guidance for Analysis, limited to the installed renderer's functions."""
    descriptions = {
        "heatmap": "Show already-calculated values in a two-dimensional cell matrix. Map x/y cell coordinates and z cell values; exactly one accepted row per x/y cell. The renderer only reshapes these fields: no aggregation, normalisation, interpolation or gap filling. Categorical axes are supported. Other result columns may retain counts or context without being part of the matrix.",
        "contour": "Draw iso-value contours of an already-calculated surface. Map numeric x/y grid coordinates and numeric z surface values; exactly one accepted row per x/y grid node. A contour needs adjacent complete grid cells. The renderer only reshapes these values: no binning, interpolation of scattered observations, aggregation or gap filling. Analysis must construct any required surface in its SQL and declare its method, grid resolution and extent. This is distinct from density_contour, which bins observations.",
        "area": "Show cumulative magnitude and changing composition over an ordered dimension; expects ordered positions, values and optional series.",
        "bar": "Compare category magnitudes or rankings; expects categories and numeric values, optionally grouped or stacked.",
        "bar_polar": "Compare magnitudes around directions or cyclic categories; expects angular positions and radial values.",
        "box": "Compare medians, spread and outliers between groups; expects individual numeric observations and optional categories.",
        "choropleth": "Compare values across geographic regions on a projected map; expects recognised region identifiers and numeric values.",
        "choropleth_map": "Compare regions on a tile map; requires matching boundary geometry, which this renderer cannot currently supply.",
        "density_contour": "Contour observation counts in x/y bins with this renderer's defaults. Color separates groups rather than defining contour levels. Supplying z does not make these iso-value contours of that measurement; this renderer does not expose a different histfunc for this function. It cannot construct an irregular measured surface.",
        "density_heatmap": "Reveal hotspots and bands by binning observations across two dimensions; z is aggregated within bins, not interpolated into a measurement grid.",
        "density_map": "Reveal geographic concentrations or weighted hotspots; expects latitude/longitude in degrees and an optional intensity measure.",
        "ecdf": "Compare percentiles and distribution tails; turns numeric observations into cumulative proportions, optionally grouped.",
        "funnel": "Compare quantities across ordered process stages to show progression or attrition; expects stage labels and values.",
        "funnel_area": "Show the relative sizes of ordered stages as funnel areas; expects stage labels and numeric values.",
        "histogram": "Explore distribution shape, frequency and tails; numeric observations are automatically binned and counted.",
        "icicle": "Explore hierarchy and relative size with adjacent rectangles; expects hierarchy levels or parent/child identifiers and optional values.",
        "imshow": "Reveal patterns in a numeric matrix or regular raster, such as a value grid or correlation matrix; expects an already-shaped matrix.",
        "line": "Show trends, profiles or transitions over time, distance or another ordered dimension; expects ordered positions, values and optional series.",
        "line_3d": "Show a trajectory or ordered profile through three numeric dimensions; expects ordered x/y/z observations.",
        "line_geo": "Show geographic routes or connections on a projected map; expects ordered latitude/longitude in degrees or recognised locations.",
        "line_map": "Show geographic tracks or routes over a tile map; expects ordered latitude/longitude in degrees and optional groups.",
        "line_polar": "Show directional or cyclic profiles; expects ordered angular positions, radial values and optional series.",
        "line_ternary": "Show an ordered path through three-component compositions; expects three component values per observation in sequence.",
        "parallel_categories": "Explore associations and combinations across several categorical dimensions; expects categorical columns for individual observations.",
        "parallel_coordinates": "Explore multivariate profiles, clusters and unusual combinations; expects several numeric dimensions per observation.",
        "pie": "Show parts of a whole, especially with a few categories; expects category labels and non-negative component values.",
        "scatter": "Explore relationships, clusters and individual outliers between two numeric variables, including planar spatial coordinates; expects paired observations.",
        "scatter_3d": "Explore relationships or spatial structure across three numeric dimensions; expects x/y/z observations with optional colour or size measures.",
        "scatter_geo": "Show locations and geographic variation on a projected map; expects latitude/longitude in degrees or recognised geographic locations.",
        "scatter_map": "Show locations and local geographic patterns on a tile map; expects latitude/longitude in degrees and optional colour or size measures.",
        "scatter_matrix": "Explore pairwise relationships and outliers across several numeric variables; expects multiple numeric columns per observation.",
        "scatter_polar": "Explore relationships between direction or cyclic position and magnitude; expects angular positions and radial values.",
        "scatter_ternary": "Explore balance, clusters and outliers among three components; expects three non-negative component values per observation.",
        "strip": "Compare individual observations across categories while retaining clusters and outliers; expects categories and numeric observations.",
        "sunburst": "Explore hierarchical composition from root to leaves using concentric rings; expects hierarchy levels or parent/child identifiers and optional values.",
        "timeline": "Compare event durations, overlaps and sequences; expects start/end dates and optional entity or category labels.",
        "treemap": "Explore hierarchical composition using nested rectangle areas; expects hierarchy levels or parent/child identifiers and optional values.",
        "violin": "Compare distribution shapes, modes and tails across groups; expects individual numeric observations and optional categories.",
    }
    return {
        name: descriptions.get(name) or " ".join((inspect.getdoc(getattr(px, name)) or "").split("\n\n", 1)[0].split())
        for name in plot_capabilities()
    }


PLOT_GUIDES = {
    "contour": {
        "needs": "One row per grid node, with numeric x, y and z. Nodes in the same column share exactly the same x, and nodes in the same row exactly the same y. Empty nodes are fine and stay as gaps. Unique positions do not make a grid, and neither does a regular layout whose recorded positions are slightly off.",
        "to_prepare": "If positions sit close to a regular spacing, align x and y to it in the final SQL and return the aligned values; the measured values stay as they are. If positions are irregular, average them into cells when their spacing supports it. State the method, the resolution and the largest shift. Nearly every row should be in a complete cell.",
        "not_a_substitute": "density_heatmap, density_contour and a coloured scatter do not replace a contour.",
    },
    "heatmap": {
        "needs": "One row per cell, with the value already calculated. Only the cell value is visible: sample sizes and other fields are not shown. Axes follow row order.",
        "to_prepare": "Order the rows so that ordered groups run in their natural order. If cell sizes are small or uneven, say so in the result's text.",
        "not_a_substitute": "density_heatmap adds values up and does not replace a heatmap of calculated values.",
    },
    "density_heatmap": {
        "needs": "Individual observations. Colour is the number of rows in each bin or, when z is given, the sum of z. It is never a level or an average. Hover fields are lost.",
        "to_prepare": "Use it only for how observations are distributed. If values are heavily skewed, consider log_x or log_y.",
        "not_a_substitute": "It does not replace a contour or a heatmap of measured values.",
    },
    "density_contour": {
        "needs": "Individual observations. The lines show how many rows fall in each area, even when z is given. A numeric field on color makes one set of lines for every value.",
        "to_prepare": "Use it only for where observations are concentrated.",
        "not_a_substitute": "It does not replace a contour of measured values.",
    },
    "scatter_map": {
        "needs": "Latitude and longitude in degrees. Eastings, northings and other coordinates in metres are not degrees, and nothing converts them.",
        "to_prepare": "If the points do not fall on the globe, use scatter with x and y. It also supports size and color.",
        "not_a_substitute": "A background map is not a reason to use coordinates that do not fit.",
    },
    "line": {
        "needs": "Rows ordered by series and then by x. Each field on color, symbol, line_dash or a facet splits the lines further. All measures share one y axis. A missing row does not break a line.",
        "to_prepare": "Split only by the field the question compares. If a second measure must be compared, return a shape that shows it, or a separate result.",
        "not_a_substitute": "Hover does not show a comparison.",
    },
}
NO_PLOT_GUIDANCE = "No additional guidance."


def mapped_fields(columns: dict, arguments) -> list[str]:
    values = (columns[argument] for argument in arguments)
    return list(dict.fromkeys(name for value in values
                              for name in (value if isinstance(value, list) else [value])))


def complete_cell_rows(frame: pd.DataFrame, x: str, y: str, z: str) -> int:
    """Count rows on a filled square of neighbouring nodes without building the dense grid."""
    rows = frame[[x, y, z]].dropna(subset=[x, y])
    nodes = list(zip(rows[x].rank(method="dense").astype(int), rows[y].rank(method="dense").astype(int)))
    filled = {node for node, present in zip(nodes, rows[z].notna()) if present}
    complete = set()
    for a, b in filled:
        square = {(a, b), (a + 1, b), (a, b + 1), (a + 1, b + 1)}
        if square <= filled:
            complete |= square
    return sum(node in complete for node in nodes)


def grid_facts(frame: pd.DataFrame, function: str, x: str, y: str, z: str) -> list[str]:
    facts = [f"{frame[x].nunique():,} distinct x, {frame[y].nunique():,} distinct y."]
    shared = int(frame.duplicated([x, y], keep=False).sum())
    if shared:
        facts.append(f"{shared:,} rows share a node with another row.")
    if function == "heatmap":
        filled = len(frame.dropna(subset=[x, y, z])[[x, y]].drop_duplicates())
        facts.append(f"{filled:,} of {frame[x].nunique() * frame[y].nunique():,} cells are filled.")
        for axis, field in (("x", x), ("y", y)):
            values = [str(value) for value in frame[field].dropna().drop_duplicates()]
            tail = ", ..." if len(values) > 8 else "."
            facts.append(f"{axis} runs: {', '.join(values[:8])}{tail}")
    return facts


def globe_fact(frame: pd.DataFrame, lat: str, lon: str) -> str:
    north, east = (frame[name].astype(float) if pd.api.types.is_numeric_dtype(frame[name])
                   else pd.Series(float("nan"), index=frame.index) for name in (lat, lon))
    on_globe = int((north.between(-90, 90) & east.between(-180, 180)).sum())
    fact = f"{on_globe:,} of {len(frame):,} points fall on the globe."
    if north.notna().any() and east.notna().any():
        fact += (f" lat runs {north.min():,.1f} to {north.max():,.1f},"
                 f" lon {east.min():,.1f} to {east.max():,.1f}.")
    return fact


def bin_fact(trace, columns: dict) -> str:
    if trace.histfunc in (None, "count"):
        return "Each bin shows the number of rows."
    value = columns.get("z") or columns["y" if trace.orientation == "v" else "x"]
    return f"Each bin shows the {trace.histfunc} of {', '.join(value) if isinstance(value, list) else value}."


def describe_plot_rows(frame: pd.DataFrame, function: str, columns: dict) -> tuple[str, bool]:
    """Say what the plot makes of these rows, and whether the renderer can draw it."""
    facts = [f"{len(frame):,} rows."]
    single = {key: name for key, name in columns.items() if isinstance(name, str) and name in frame.columns}
    complete, too_large = None, False
    if function in GRID_PLOTS and {"x", "y", "z"} <= single.keys():
        x, y, z = (single[key] for key in ("x", "y", "z"))
        facts += grid_facts(frame, function, x, y, z)
        too_large = frame[x].nunique() * frame[y].nunique() > MAX_TESTED_CELLS
        numeric = all(pd.api.types.is_numeric_dtype(frame[field]) for field in (x, y))
        if function == "contour" and numeric and len({x, y, z}) == 3:
            complete = complete_cell_rows(frame, x, y, z)
            facts.append(f"{complete:,} of {len(frame):,} rows are in a complete cell.")
    on_map = {"lat", "lon"} <= single.keys()
    if on_map:
        facts.append(globe_fact(frame, single["lat"], single["lon"]))

    # Rendering a contour pivots a dense grid, which scattered points cannot afford.
    figure, reason = None, "no complete adjacent grid cell"
    drawable = complete != 0
    with PLOTLY_LOCK:
        if drawable and not too_large:
            try:
                figure = render_plot(frame, PlottingPlan(function=function, columns=columns,
                                                         filters=[], options={}), "")
            except (ValueError, TypeError, KeyError, NotImplementedError) as exc:
                drawable, reason = False, " ".join(str(exc).split())[:200].rstrip(".")
        if figure is not None and figure.data and function not in GRID_PLOTS and not on_map:
            if function in BINNED_PLOTS:
                facts.append(bin_fact(figure.data[0], columns))
            if (function not in BINNED_PLOTS or function == "density_contour") and len(figure.data) > 1:
                facts.append(f"{len(figure.data):,} separate series.")

    shown = mapped_fields(columns, columns.keys() - HOVER_ARGUMENTS)
    hover = [name for name in mapped_fields(columns, HOVER_ARGUMENTS & columns.keys()) if name not in shown]
    if hover:
        facts.append(f"Only in hover: {', '.join(hover)}.")
    if function == "heatmap":
        unmapped = [name for name in frame.columns if name not in mapped_fields(columns, columns)]
        if unmapped:
            facts.append(f"Not shown: {', '.join(unmapped)}.")
    if not drawable:
        facts.append(f"The renderer cannot draw this plot from these rows: {reason}.")
    return " ".join(facts), drawable


def describe_plot_views(frame: pd.DataFrame, function: str, columns: dict, variant_field: str | None = None,
                        max_charts: int | None = None) -> tuple[str, str, bool] | None:
    """Describe the first figure that cannot be drawn, else the first; each variant value is a figure.

    None when there are more figures than allowed, which acceptance rejects.
    """
    if frame.empty:
        return "", "0 rows.", True
    views = [("", frame)]
    if variant_field in frame.columns:
        views = [(f" ({variant_field} = {'null' if pd.isna(value) else value})", rows)
                 for value, rows in frame.groupby(variant_field, dropna=False, sort=False)]
        if max_charts is not None and len(views) > max_charts:
            return None
    first = None
    for view, rows in views:
        facts, drawable = describe_plot_rows(rows, function, columns)
        if not drawable:
            return view, facts, drawable
        first = first or (view, facts, drawable)
    return first


def plot_guidance(function: str, facts: str | None) -> dict:
    guide = PLOT_GUIDES.get(function)
    rows = {"your_rows": facts} if facts else {}
    if guide is None:
        return {"plot": function, **rows, "guidance": NO_PLOT_GUIDANCE}
    return {"plot": function, "needs": guide["needs"], **rows,
            "to_prepare": guide["to_prepare"], "not_a_substitute": guide["not_a_substitute"]}


def validate_plot_arguments(plot: PlottingPlan) -> None:
    supported = plot_capabilities().get(plot.function)
    if supported is None:
        raise ValueError(f"Unsupported Plotly function: {plot.function}")
    errors = []
    for argument in plot.columns:
        if argument not in supported["columns"]:
            hint = "; place presentation settings in options" if argument in supported["options"] else ""
            errors.append(f"Unsupported plot column argument for {plot.function}: {argument}{hint}")
    invalid_options = sorted(set(plot.options) - set(supported["options"]))
    if invalid_options:
        errors.append(f"Unsupported plot presentation option for {plot.function}: {', '.join(invalid_options)}")
    if errors:
        raise ValueError("; ".join(errors))
    validate_plot_template(plot.options)


def representation_selections(database: Path, spec: AnalysisSpec, result: AcceptedAnalysisResult):
    """Present every representation Analysis supplied; never compute a new grain."""
    if not spec.variant_field:
        return [(None, [])]
    field = '"' + spec.variant_field.replace('"', '""') + '"'
    with connect(database, read_only=True) as con:
        values = con.execute(f"SELECT DISTINCT {field} FROM {result.relation} ORDER BY {field}").fetchall()
    selections = []
    for (value,) in values:
        if value is None:
            selections.append(("Unspecified representation", [ResultFilter(field=spec.variant_field, operator="is_null", values=[])]))
        else:
            scalar = value if isinstance(value, (str, int, float, bool)) else str(value)
            selections.append((str(value), [ResultFilter(field=spec.variant_field, operator="eq", values=[scalar])]))
    return selections


def validate_plot_spec(plot: PlottingPlan, result: AcceptedAnalysisResult,
                       selection: list[ResultFilter] | None = None) -> None:
    validate_plot_arguments(plot)
    if plot.filters != (selection or []):
        raise ValueError("Plot filters must equal the supplied presentation selection; no additional population filters")
    available = set(result.columns)
    for argument, value in plot.columns.items():
        names = value if isinstance(value, list) else [value]
        if not names or any(name not in available for name in names):
            raise ValueError(f"Plot references a missing accepted-result column: {argument}={value}")
    for selection in plot.filters:
        if selection.field not in available:
            raise ValueError(f"Plot filter references missing accepted-result column: {selection.field}")
        if selection.operator == "eq" and len(selection.values) != 1:
            raise ValueError("Plot eq filter needs one value")
        if selection.operator == "in" and not selection.values:
            raise ValueError("Plot in filter needs values")
        if selection.operator == "is_null" and selection.values:
            raise ValueError("Plot is_null filter takes no values")


def accepted_result_plot_schema(
    result: AcceptedAnalysisResult,
    selection: list[ResultFilter] | None = None,
    *,
    frame: pd.DataFrame,
    title: str = "",
) -> type[PlottingPlan]:
    """Return contract and rendering errors to the existing SDK correction loop."""
    exact_selection = [item.model_copy(deep=True) for item in (selection or [])]

    class AcceptedResultPlottingPlan(PlottingPlan):
        @model_validator(mode="after")
        def accepted_result_contract(self):
            validate_plot_candidate(frame, self, result, exact_selection, title)
            return self

    return AcceptedResultPlottingPlan


def validate_plot_candidate(frame: pd.DataFrame, plot: PlottingPlan, result: AcceptedAnalysisResult,
                            selection: list[ResultFilter], title: str):
    """Use the real renderer, retaining concise errors for model correction."""
    try:
        validate_plot_spec(plot, result, selection)
        figure = render_plot(frame, plot, title)
        if not figure.data and not filter_frame(frame, plot.filters).empty:
            raise ValueError("Renderer returned no traces for nonempty selected data")
        return figure
    except (ValueError, TypeError, KeyError, NotImplementedError) as exc:
        detail = " ".join(str(exc).split())[:350]
        hint = "Correct the encoding using the supported arguments and exact selection; retain the essential analytical comparisons."
        raise PlotValidationError(f"{plot.function}: {detail}. {hint}") from exc


def filter_frame(frame: pd.DataFrame, filters: list[ResultFilter]) -> pd.DataFrame:
    for selection in filters:
        if selection.field not in frame.columns:
            raise ValueError(f"Plot filter references missing result column: {selection.field}")
        series = frame[selection.field]
        if selection.operator == "eq":
            if len(selection.values) != 1:
                raise ValueError("Plot eq filter needs one value")
            frame = frame.loc[series == selection.values[0]]
        elif selection.operator == "in":
            if not selection.values:
                raise ValueError("Plot in filter needs values")
            frame = frame.loc[series.isin(selection.values)]
        else:
            if selection.values:
                raise ValueError("Plot is_null filter takes no values")
            frame = frame.loc[series.isna()]
    return frame


def render_plot(frame: pd.DataFrame, plot: PlottingPlan, title: str):
    """Use only the executed DataFrame as Plotly's data source."""
    validate_plot_arguments(plot)
    frame = filter_frame(frame, plot.filters)
    if plot.function in GRID_PLOTS:
        return render_grid(frame, plot, title)
    if plot.function == "imshow":
        if plot.columns:
            raise ValueError("imshow uses the full DataFrame without column arguments")
        return px.imshow(frame, title=title, **plot.options)
    function = getattr(px, plot.function, None)
    if not callable(function):
        raise ValueError(f"Unknown Plotly Express function: {plot.function}")
    parameters = inspect.signature(function).parameters
    if "data_frame" not in parameters or "title" not in parameters:
        raise ValueError(f"Unsupported Plotly Express function: {plot.function}")
    for argument, value in plot.columns.items():
        if argument not in PLOTLY_COLUMN_ARGUMENTS or argument not in parameters:
            raise ValueError(f"Unsupported plot column argument: {argument}")
        names = value if isinstance(value, list) else [value]
        if not names or any(name not in frame.columns for name in names):
            raise ValueError(
                f"Plot references a missing result column: {argument}={value}"
            )
    return function(frame, title=title, **plot.columns, **plot.options)


def render_grid(frame: pd.DataFrame, plot: PlottingPlan, title: str):
    """Reshape explicitly mapped cell values; never choose or compute their meaning."""
    if set(plot.columns) != {"x", "y", "z"} or any(not isinstance(v, str) for v in plot.columns.values()):
        raise ValueError(f"{plot.function} requires one exact field each for x, y and z")
    x, y, z = (plot.columns[key] for key in ("x", "y", "z"))
    if len({x, y, z}) != 3:
        raise ValueError(f"{plot.function} requires distinct x, y and z fields")
    if frame[[x, y]].isna().any().any():
        raise ValueError("Grid coordinates must be present; missing locations cannot identify cells")
    if frame.duplicated([x, y]).any():
        raise ValueError("Grid coordinates are duplicated; Analysis must return one value per cell. No aggregation is performed.")
    if not pd.api.types.is_numeric_dtype(frame[z]):
        raise ValueError("Grid z values must be numeric")
    if frame[[x, y, z]].isin([float("inf"), float("-inf")]).any().any():
        raise ValueError("Grid coordinates and values cannot be infinite")
    # Pivot performs no aggregation. Preserve first-seen category order for heatmaps.
    grid = frame.pivot(index=y, columns=x, values=z)
    if plot.function == "heatmap":
        grid = grid.reindex(index=frame[y].drop_duplicates(), columns=frame[x].drop_duplicates())
    else:
        if not all(pd.api.types.is_numeric_dtype(frame[field]) for field in (x, y)):
            raise ValueError("Contour grid coordinates must be numeric")
        valid = grid.notna().to_numpy()
        if min(valid.shape) < 2 or not (
            valid[:-1, :-1] & valid[1:, :-1] & valid[:-1, 1:] & valid[1:, 1:]
        ).any():
            raise ValueError("Contour has no complete adjacent grid cell. Analysis must supply surface grid values; scattered observations cannot be interpolated by Plotting.")
    layout_options = {k: v for k, v in plot.options.items() if k in {"width", "height", "template"}}
    trace_options = {k: v for k, v in plot.options.items() if k not in layout_options}
    figure = go.Figure(GRID_PLOTS[plot.function](x=grid.columns.tolist(), y=grid.index.tolist(),
        z=grid.to_numpy(), connectgaps=False, colorbar={"title": z}, **trace_options))
    figure.update_layout(title=title, xaxis_title=x, yaxis_title=y, **layout_options)
    return figure
