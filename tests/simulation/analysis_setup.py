"""Notebook setup and presentation-data preparation for battery analyses."""
from __future__ import annotations

from pathlib import Path

import pandas as pd


RESULTS_DIR = Path(__file__).resolve().parent / "results"

SORTING_CRITERIA = [
    "scenario_id",
    "policy",
    "batch",
    "error",
    "paral",
    "carb_saving",
    "path",
]
REPEATED_RUN_GROUP_COLUMNS = ["scenario_id", "run_id", "policy", "batch"]
SORT_BY_CARB = ["scenario_id", "carb_saving"]

POLICY_NAME_MAP = {
    "online_random_slot": "random_slotflav",
    "online_arrival_slot": "random_flav",
    "online_random_flav": "random_flav",
    "online_random_slotflav": "random_slotflav",
    "offline_random_slot": "offline_random_slotflav",
    "offline_arrival_slot": "offline_random_flav",
    "online_2f": "2f",
    "online_singleton_best": "singleton_best",
    "online_ant_colony": "ant_colony",
    "online_bandit": "bandit",
    "online_hazard": "hazard",
}

SHOW_SCENARIO_HEADINGS = True
SHOW_SCENARIO_COLORS = True
SCENARIO_COLOR_THEME = "dark"


def configure_analysis_notebook() -> None:
    """Apply shared plotting, table-formatting, and scenario-display defaults."""
    import matplotlib.pyplot as plt

    from analysis_helpers import configure_scenario_display

    pd.set_option("display.float_format", "{:.2f}".format)
    pd.set_option("styler.format.precision", 2)
    pd.set_option("display.max_columns", None)
    pd.set_option("display.max_rows", 5)
    plt.rcParams["figure.dpi"] = 85
    configure_scenario_display(
        show_headings=SHOW_SCENARIO_HEADINGS,
        show_colors=SHOW_SCENARIO_COLORS,
        color_theme=SCENARIO_COLOR_THEME,
    )


def configure_interactive_display() -> None:
    """Set up the notebook's interactive tables, plots, and table alignment."""
    import itables
    import plotly.io as pio
    from IPython.display import HTML, display
    from itables import init_notebook_mode

    itables.options.allow_html = True
    init_notebook_mode(all_interactive=True)
    pio.renderers.default = "notebook"
    display(
        HTML(
            """
<style>
    /* Align markdown outputs and tables in VS Code/Jupyter. */
    .rendered_html,
    .jp-RenderedHTMLCommon,
    div[data-mime-type="text-markdown"] {
        display: flex !important;
        flex-direction: column !important;
        align-items: flex-start !important;
    }

    /* Keep exported notebook tables left-aligned. */
    .rendered_html table,
    .jp-RenderedHTMLCommon table,
    div[data-mime-type="text-markdown"] table {
        margin-left: 0 !important;
        margin-right: auto !important;
        display: table !important;
    }
</style>
"""
        )
    )


def prepare_analysis_data(data: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Normalize aggregate results for analysis without changing saved source data."""
    if not isinstance(data, pd.DataFrame):
        raise TypeError("data must be a pandas DataFrame")

    required_columns = {
        "thresh",
        "policy",
        "reqs_fallback_assigned",
        "peak_concurrent_workers",
        "path",
    }
    missing_columns = sorted(required_columns - set(data.columns))
    if missing_columns:
        raise ValueError(f"Aggregate results are missing columns: {missing_columns}")

    from analysis_helpers import set_scenario_color_source, sort_by_criteria

    df_all = data.copy()
    df_all["thresh"] = df_all["thresh"].round(1)
    df_all["policy"] = df_all["policy"].replace(POLICY_NAME_MAP)
    df_all["fallback"] = df_all["reqs_fallback_assigned"]

    columns = df_all.columns.tolist()
    fallback_index = columns.index("fallback")
    fallback_source_index = columns.index("reqs_fallback_assigned")
    if fallback_index != fallback_source_index:
        columns.insert(fallback_source_index, columns.pop(fallback_index))
        df_all = df_all[columns]

    df_all = df_all.drop(columns=["reqs_fallback_assigned", "peak_concurrent_workers"])
    df_all = sort_by_criteria(df_all, SORTING_CRITERIA).reset_index(drop=True)
    set_scenario_color_source(df_all)
    return df_all


def aggregate_analysis_data(
    prefix_regex: str = r"^T",
) -> tuple[pd.DataFrame]:
    """Aggregate battery runs, validate the saved artifact, and prepare notebook views."""
    from nb_utils import require_output_schema
    import save_results

    df_all = save_results.aggregate_and_save(
        prefix_regex=prefix_regex,
        sort_by=SORTING_CRITERIA,
    )
    require_output_schema(
        RESULTS_DIR / "aggregated_battery_results.csv",
        schema_name="carbonshift.battery-aggregate",
    )
    return prepare_analysis_data(df_all)


__all__ = [
    "POLICY_NAME_MAP",
    "REPEATED_RUN_GROUP_COLUMNS",
    "RESULTS_DIR",
    "SCENARIO_COLOR_THEME",
    "SHOW_SCENARIO_COLORS",
    "SHOW_SCENARIO_HEADINGS",
    "SORTING_CRITERIA",
    "SORT_BY_CARB",
    "aggregate_analysis_data",
    "configure_analysis_notebook",
    "configure_interactive_display",
    "prepare_analysis_data",
]
