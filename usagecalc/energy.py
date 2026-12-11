"""Published resource-use scenarios, never client-side measurements.

NO JOULE COUNT REACHES A CLIENT. Nothing in the session store measures energy,
and nothing this package can compute will change that. What follows applies
published per-query figures to a request count, which is AN ESTIMATE STAPLED
TO A FACT - and the dashboard says so in those words rather than presenting
the product as a measurement.

The spread between the lowest and highest published scenario is a factor of
24. Collapsing that to a single number would be false precision dressed as
accounting, so `energy()` returns the whole bracket and the renderer prints
all of it.

Every constant carries the sentence it was read from, so a reader can check it
rather than trust it. A project wanting different figures passes its own
scenarios; a project wanting none passes `energy=False` to the builder.
"""

import re

from .store import StoreError

ENERGY_SOURCE = {
    "title": "Energy Use of AI Inference: Efficiency Pathways and Test-Time Compute",
    "authors": "Oviedo, Kazhamiaka, Choukse, Kim, Luers, Nakagawa, Bianchini, "
               "Lavista Ferres",
    "venue": "Joule, 2025 (Microsoft Research)",
    "url": "https://www.microsoft.com/en-us/research/publication/"
           "energy-use-of-ai-inference-efficiency-pathways-and-test-time-compute",
    "rating": "5/5 VERIFIED for the figures; 2/5 for their application here",
    "locus": "we estimate a median energy per query of 0.34 Wh (IQR: 0.18-0.67) "
             "for frontier-scale models (>200 billion parameters) ... Extending "
             "to test-time scaling scenarios with 15x more tokens per typical "
             "query, the median energy rises 13-fold to 4.32 Wh",
}
ENERGY_SCENARIOS = [
    ("Traditional query, IQR low", 0.18),
    ("Traditional query, median", 0.34),
    ("Traditional query, IQR high", 0.67),
    ("Test-time scaling, median", 4.32),
]
# "The average U.S. household consumes about 10,500 kilowatthours (kWh) of
# electricity per year." - US EIA, Electricity use in homes. 5/5 VERIFIED.
HOUSEHOLD_KWH_PER_YEAR = 10500
HOUSEHOLD_SOURCE = {
    "locus": "The average U.S. household consumes about 10,500 kilowatthours "
             "(kWh) of electricity per year.",
    "url": "https://www.eia.gov/energyexplained/use-of-energy/"
           "electricity-use-in-homes.php",
    "venue": "US Energy Information Administration",
}

OPENAI_RESOURCE_SOURCE = {
    "title": "How much water and electricity does AI use?",
    "url": "https://openai.com/index/how-much-water-and-electricity-does-ai-use/",
    "report_url": "https://cdn.openai.com/pdf/inference-energy-and-water-use.pdf",
    "published": "2026-12-09",
    "study_period": "2026-07",
    "population": "ChatGPT and Codex queries; just over a quarter of OpenAI's "
                  "inference capacity sampled.",
}
OPENAI_RESOURCE_BASELINES = (
    ("mean", "Mean (query-mix extrapolation)", 2.9, 0.97, 11.0),
    ("median", "Median per-query scenario", 0.33, 0.002, 0.91),
    ("p90", "90th-percentile per-query scenario", 2.7, 1.0, 11.0),
)


def _resource_totals(requests, electricity_wh, direct_water_ml, grid_water_ml):
    return {
        "electricity_kwh": round(requests * electricity_wh / 1000.0, 9),
        "data_center_water_l": round(requests * direct_water_ml / 1000.0, 9),
        "electricity_water_l_us": round(requests * grid_water_ml / 1000.0, 9),
    }


def _model_provider(model):
    name = (model or "").lower()
    if name.startswith("claude"):
        return "Anthropic"
    if name.startswith(("gpt-", "chatgpt", "codex")) or re.match(
            r"^o[134](?:-|$)", name):
        return "OpenAI"
    if name.startswith("gemini"):
        return "Google"
    return "Other / unknown"


def resource_consumption(models):
    """Apply OpenAI's query statistics to model request counts as a proxy."""
    counts = {}
    for row in models:
        requests = row["requests"]
        if isinstance(requests, bool) or not isinstance(requests, int) or requests < 0:
            raise StoreError("resource estimates require non-negative integer "
                             "request counts")
        model = row.get("model")
        if model is not None and not isinstance(model, str):
            raise StoreError("resource estimates require model names to be strings")
        provider = _model_provider(model)
        counts[provider] = counts.get(provider, 0) + requests

    requests = sum(counts.values())
    scenarios = []
    for statistic, label, wh, direct_ml, grid_ml in OPENAI_RESOURCE_BASELINES:
        scenario = {
            "statistic": statistic,
            "label": label,
            "electricity_wh_per_query": wh,
            "data_center_water_ml_per_query": direct_ml,
            "electricity_water_ml_per_query_us": grid_ml,
        }
        scenario.update(_resource_totals(requests, wh, direct_ml, grid_ml))
        scenarios.append(scenario)

    _, _, mean_wh, mean_direct_ml, mean_grid_ml = OPENAI_RESOURCE_BASELINES[0]
    providers = []
    for provider, count in sorted(counts.items()):
        row = {
            "provider": provider,
            "requests": count,
            "intensity_multiplier": 1.0,
            "measured": False,
        }
        row.update(_resource_totals(count, mean_wh, mean_direct_ml, mean_grid_ml))
        providers.append(row)

    return {
        "requests": requests,
        "measured": False,
        "source": OPENAI_RESOURCE_SOURCE,
        "scenarios": scenarios,
        "providers": providers,
        "assumptions": [
            "ESTIMATE, NOT MEASURED. One ledger model request is treated as one "
            "OpenAI study query. The study instead counts a user request and "
            "all steps needed to answer it, so an agent's many model requests "
            "are not equivalent units. No query-level grouping is available here.",
            "The mean extrapolates only if the workload matches the sampled "
            "query mix. Median and p90 products are per-query scenarios, NOT "
            "the median or p90 of total consumption, bounds, or confidence "
            "intervals. Each metric's percentile is separate, not one query.",
            "Every model family uses the same 1x OpenAI intensity assumption, "
            "including OpenAI models used through Copilot. Other providers "
            "are conditional proxies, not measured comparisons. Model names "
            "infer publishers, not serving infrastructure. Tokens, prices, "
            "caching, and model size do not determine energy here.",
            "Electricity and data-center water cover sampled global sites; "
            "electricity-generation water is U.S.-only. Water columns remain "
            "separate and must not be added into a global water total.",
            "The July 2026 snapshot excludes API traffic, training, data-center "
            "construction, and chip manufacturing. Applying it to Copilot or "
            "other products is extrapolation, not a lifecycle footprint.",
        ],
    }


def energy(requests, scenarios=None):
    """Bracket the electricity, and refuse to collapse it to one number."""
    scenarios = scenarios or ENERGY_SCENARIOS
    per_day = HOUSEHOLD_KWH_PER_YEAR / 365.0
    rows = []
    for name, wh in scenarios:
        kwh = requests * wh / 1000.0
        rows.append({
            "scenario": name,
            "wh_per_request": wh,
            "kwh": round(kwh, 3),
            "household_hours": round(kwh / per_day * 24, 2),
        })
    return {
        "requests": requests,
        "scenarios": rows,
        "spread": round(rows[-1]["kwh"] / rows[0]["kwh"], 1) if rows[0]["kwh"] else None,
        "measured": False,
        "why_neither_regime_fits": (
            "The published regimes are separated by output length. An agentic "
            "coding workload is not separated that way: its requests are short "
            "in output and extremely long in input, and almost all of that "
            "input is served from a prompt cache. The bracket below is "
            "therefore wider than the truth in one direction and narrower in "
            "another, and no arithmetic available here can close it."
        ),
        "source": ENERGY_SOURCE,
        "household_source": HOUSEHOLD_SOURCE,
    }
