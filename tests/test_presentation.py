import pandas as pd
import plotly.express as px
import plotly.io as pio

from src.ui.presentation import format_chart


def test_saved_categorical_bars_do_not_gain_colour_scales():
    frame = pd.DataFrame({
        "channel": ["Online", "Store", "Online", "Store"],
        "subscription": ["Basic", "Basic", "Plus", "Plus"],
        "customers": [118, 15, 81, 8],
    })
    figure = px.bar(frame, x="channel", y="customers", color="subscription",
                    barmode="group", facet_col="subscription")
    figure.update_yaxes(range=[0, 125])
    # Exercise the same Plotly JSON round trip as saved dashboards.
    figure = pio.from_json(figure.to_json())
    before = figure.to_plotly_json()

    format_chart(figure)

    after = figure.to_plotly_json()
    assert "coloraxis" not in after["layout"]
    assert after["layout"]["barmode"] == "group"
    for original, formatted in zip(before["data"], after["data"]):
        assert formatted["marker"] == original["marker"]
        assert formatted["x"] == original["x"]
        assert formatted["y"] == original["y"]
    for name, axis in before["layout"].items():
        if name.startswith(("xaxis", "yaxis")):
            assert after["layout"][name].get("range") == axis.get("range")
