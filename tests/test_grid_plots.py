import pandas as pd
import pytest
from pydantic import ValidationError

from src.core.contracts import AcceptedAnalysisResult, PlottingPlan
from src.visualisation import accepted_result_plot_schema, render_plot


def proposal(function):
    return PlottingPlan(function=function, columns={'x': 'first', 'y': 'second', 'z': 'reading'}, options={})


def test_heatmap_preserves_rates_and_category_order_without_aggregation():
    frame = pd.DataFrame({'first': ['older', 'younger', 'older', 'younger'],
        'second': ['premium', 'premium', 'basic', 'basic'], 'reading': [.2, .8, .1, .4],
        'denominator': [10, 100, 50, 25]})
    fig = render_plot(frame, proposal('heatmap'), 'Rates', [])
    assert fig.data[0].type == 'heatmap'
    assert list(fig.data[0].x) == ['older', 'younger']
    assert list(fig.data[0].y) == ['premium', 'basic']
    assert fig.data[0].z.tolist() == [[.2, .8], [.1, .4]]
    assert fig.data[0].connectgaps is False


def test_contour_renders_exact_agent_supplied_surface_independent_of_row_order():
    frame = pd.DataFrame({'first': [2, 0, 2, 0], 'second': [3, 0, 0, 3],
                          'reading': [5.0, 0.0, 2.0, 3.0]})
    fig = render_plot(frame, proposal('contour'), 'Surface', [])
    assert fig.data[0].type == 'contour'
    assert list(fig.data[0].x) == [0, 2]
    assert list(fig.data[0].y) == [0, 3]
    assert fig.data[0].z.tolist() == [[0.0, 2.0], [3.0, 5.0]]
    assert fig.data[0].connectgaps is False


@pytest.mark.parametrize('function', ['heatmap', 'contour'])
def test_duplicate_cells_return_feedback_instead_of_summing(function):
    frame = pd.DataFrame({'first': [0, 0], 'second': [0, 0], 'reading': [.2, .8]})
    result = AcceptedAnalysisResult(result_id='result_00', relation='analysis.result_00', row_count=2,
        columns={'first': 'INTEGER', 'second': 'INTEGER', 'reading': 'DOUBLE'}, profile=[])
    schema = accepted_result_plot_schema(result, frame=frame)
    with pytest.raises(ValidationError, match='No aggregation is performed'):
        schema.model_validate(proposal(function).model_dump())


def test_scattered_points_do_not_silently_become_an_interpolated_surface():
    frame = pd.DataFrame({'first': [0, 1, 2, 3], 'second': [0, 1, 2, 3], 'reading': [1., 2., 3., 4.]})
    with pytest.raises(ValueError, match='no complete adjacent grid cell'):
        render_plot(frame, proposal('contour'), 'Scattered values', [])


def test_heatmap_keeps_missing_cells_missing():
    frame = pd.DataFrame({'first': ['a', 'b', 'a'], 'second': ['low', 'low', 'high'], 'reading': [1., 2., 3.]})
    fig = render_plot(frame, proposal('heatmap'), 'Incomplete cells', [])
    assert pd.isna(fig.data[0].z[1, 1])
    assert fig.data[0].connectgaps is False


@pytest.mark.parametrize('field,value,message', [
    ('first', None, 'coordinates must be present'),
    ('reading', float('inf'), 'cannot be infinite'),
])
def test_invalid_cells_are_not_silently_rewritten(field, value, message):
    frame = pd.DataFrame({'first': [0., 1.], 'second': [0., 0.], 'reading': [.1, .2]})
    frame.loc[0, field] = value
    with pytest.raises(ValueError, match=message):
        render_plot(frame, proposal('heatmap'), 'Values', [])
