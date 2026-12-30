from src.ui.thumbnails import chart_thumbnail


def test_unreadable_data_gives_the_generic_picture():
    generic = chart_thumbnail({"data": [{"type": "pie", "values": [1, 2]}]})
    assert generic.startswith("<svg") and "<polyline" not in generic
    for figure in ({}, {"data": []}, {"data": [{"type": "bar", "y": ["a", None]}]},
                   {"data": [{"type": "heatmap", "z": "nope"}]}, {"data": [{"type": "scattermap", "lat": 5}]},
                   {"data": [{"type": "scatter", "y": {"dtype": "zz", "bdata": "!!"}}]}, None):
        assert chart_thumbnail(figure) == generic
