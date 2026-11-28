import pytest

from model_router.catalog import MODELS, Cell, Usage, cost_usd, lattice, parse_cell, step_down, step_up


def test_prices_match_catalogue_rates():
    one_million_in = Usage(input_tokens=1_000_000)
    assert cost_usd("claude-sonnet-5-5", one_million_in) == 2.00
    assert cost_usd("claude-opus-5-5", Usage(output_tokens=1_000_000)) == 20.00
    assert cost_usd("claude-fable-5-2", Usage(input_tokens=100_000, output_tokens=10_000)) == pytest.approx(1.2)
    assert cost_usd("claude-fable-5-1", Usage(input_tokens=100_000, output_tokens=10_000)) == pytest.approx(
        1.5
    )  # prior model, own rates
    assert parse_cell("claude-fable-5-1/low").label == "fable/low"  # stands for the current Fable


def test_cache_tokens_are_priced_separately():
    usage = Usage(input_tokens=1000, cache_read_tokens=100_000, cache_write_tokens=10_000)
    cost = cost_usd("claude-opus-5-5", usage)
    assert abs(cost - (1000 * 4 + 100_000 * 0.20 + 10_000 * 5.00) / 1e6) < 1e-12


def test_haiku_long_prompts_bill_five_times():
    short = cost_usd("claude-haiku-5-5", Usage(input_tokens=90_000))
    long = cost_usd("claude-haiku-5-5", Usage(input_tokens=110_000))
    assert long / short > 5


def test_parse_cell_accepts_short_names_ids_and_the_default_effort():
    assert parse_cell("opus/medium") == Cell("claude-opus-5-5", "medium")
    assert parse_cell("sonnet").effort == MODELS["claude-sonnet-5-5"].default_effort
    assert parse_cell("claude-fable-5-2/low").claude_code() == {"model": "fable", "effort": "low"}


def test_lattice_is_sorted_by_expected_cost():
    cells = lattice()
    costs = [c.expected_cost() for c in cells]
    assert costs == sorted(costs)
    assert cells[0].label == "haiku/low" and cells[-1].label == "fable/xhigh"


def test_capability_tier_dominates_effort():
    assert parse_cell("fable/low").capability > parse_cell("opus/max").capability
    assert parse_cell("opus/low").capability > parse_cell("sonnet/max").capability


def test_escalation_prefers_frontier_low_effort_over_lower_tier_max_effort():
    cells = lattice()
    assert step_up(parse_cell("sonnet/medium"), cells) == parse_cell("opus/low")
    assert step_up(parse_cell("opus/low"), cells) == parse_cell("fable/low")
    assert step_up(parse_cell("fable/low"), cells) == parse_cell("fable/xhigh")
    assert step_up(parse_cell("fable/xhigh"), cells) is None


def test_step_down_gives_up_little_capability_for_a_real_saving():
    cells = lattice()
    assert step_down(parse_cell("opus/medium"), cells) == parse_cell("opus/low")
    assert step_down(parse_cell("haiku/low"), cells) is None


def test_available_models_come_from_the_config_else_the_catalogue():
    from model_router.catalog import available_models, parse_models, worker_cell
    from model_router.paths import write_config

    assert available_models() == list(MODELS)
    write_config(models=["opus", "haiku"])
    assert available_models() == ["claude-haiku-5-5", "claude-opus-5-5"]  # catalogue order, not config order
    write_config(models="sonnet, claude-opus-5-5")
    assert available_models() == ["claude-sonnet-5-5", "claude-opus-5-5"]
    assert [c.label for c in lattice()][-1] == "opus/xhigh"
    write_config(models=["sonet"])
    assert available_models() == list(MODELS)  # a name it does not know is ignored, and the plan says so
    write_config(models=["sonet", "opus"])
    assert available_models() == ["claude-opus-5-5"]
    with pytest.raises(ValueError):
        parse_models("")
    # the best model below, at the least effort as capable (else its highest auto effort); above: the nearest effort
    assert worker_cell(parse_cell("fable/low"), ["haiku", "sonnet", "opus"]).label == "opus/xhigh"
    assert worker_cell(parse_cell("opus/low"), ["haiku", "sonnet"]).label == "sonnet/xhigh"
    assert worker_cell(parse_cell("haiku/medium"), ["sonnet", "opus"]).label == "sonnet/medium"
    assert worker_cell(parse_cell("opus/high"), ["opus"]).label == "opus/high"


def test_an_older_config_naming_unknown_models_keeps_the_known_ones():
    from model_router.catalog import MODELS, available_models, lattice, nearest_effort
    from model_router.paths import write_config

    write_config(models=["haiku", "sonnet", "opus", "fable", "vendor", "nosuch"])  # an older version's list
    assert available_models() == list(MODELS) and len(lattice()) == 16
    assert nearest_effort("max", ("low", "high")) == "high" and nearest_effort("low", ("medium",)) == "medium"
