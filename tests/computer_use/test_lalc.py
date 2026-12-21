"""Tests for the Look-and-Look-Closer (LALC) locator."""

from __future__ import annotations

import asyncio

import pytest
from PIL import Image

from cecli.helpers.computer_use.grounding.lalc import LalcConfig, LookAndLookCloser


@pytest.mark.asyncio
async def test_retry_guesses_run_concurrently_and_preserve_median():
    locator = _make_locator(max_guesses=3)
    active_retries = 0
    retry_count_started = 0
    call_index = 0
    both_retries_active = asyncio.Event()

    async def fake_guess(**_kwargs):
        nonlocal active_retries, call_index, retry_count_started
        current = call_index
        call_index += 1

        if current == 0:
            return _make_guess(
                200.0,
                200.0,
                disagreement_px=80.0,
                input_tokens=2,
                output_tokens=1,
            )

        retry_count_started += 1
        active_retries += 1

        if active_retries == 2:
            both_retries_active.set()

        await asyncio.wait_for(both_retries_active.wait(), timeout=1.0)
        active_retries -= 1
        retry_x = 100.0 if current == 1 else 300.0

        return _make_guess(
            retry_x,
            200.0,
            input_tokens=2,
            output_tokens=1,
        )

    locator._run_single_guess = fake_guess

    result = await locator.locate(_make_image(), "target")

    assert retry_count_started == 2
    assert result.guesses_executed == 3
    assert result.gate_triggered is True
    assert result.x == 200.0
    assert result.y == 200.0
    assert result.input_tokens == 6
    assert result.output_tokens == 3


@pytest.mark.asyncio
async def test_max_guesses_one_override_prevents_retries_when_gate_triggers():
    locator = _make_locator(max_guesses=3)
    calls = 0

    async def fake_guess(**_kwargs):
        nonlocal calls
        calls += 1

        return _make_guess(50.0, 60.0, disagreement_px=500.0)

    locator._run_single_guess = fake_guess

    result = await locator.locate(_make_image(), "target", max_guesses=1)

    assert calls == 1
    assert result.guesses_executed == 1
    assert result.gate_triggered is True
    assert result.gate_reasons
    assert result.x == 50.0
    assert result.y == 60.0


@pytest.mark.asyncio
async def test_default_behavior_stops_at_one_guess_without_gate():
    locator = _make_locator(max_guesses=3)
    calls = 0

    async def fake_guess(**_kwargs):
        nonlocal calls
        calls += 1

        return _make_guess(40.0, 70.0)

    locator._run_single_guess = fake_guess

    result = await locator.locate(_make_image(), "target")

    assert calls == 1
    assert result.guesses_executed == 1
    assert result.gate_triggered is False
    assert result.step1_xy == (40.0, 70.0)
    assert result.x == 40.0
    assert result.y == 70.0


@pytest.mark.asyncio
async def test_default_behavior_uses_config_max_guesses_for_median():
    locator = _make_locator(max_guesses=3)
    calls = 0
    retry_xs = [10.0, 60.0]

    async def fake_guess(**_kwargs):
        nonlocal calls
        current = calls
        calls += 1

        if current == 0:
            return _make_guess(20.0, 30.0, disagreement_px=80.0)

        return _make_guess(retry_xs[current - 1], 30.0)

    locator._run_single_guess = fake_guess

    result = await locator.locate(_make_image(), "target")

    assert calls == 3
    assert result.guesses_executed == 3
    assert result.gate_triggered is True
    assert result.x == 20.0
    assert result.y == 30.0


def _make_locator(max_guesses: int = 3) -> LookAndLookCloser:
    return LookAndLookCloser(
        client=object(),
        config=LalcConfig(max_guesses=max_guesses),
        mode_family="choice",
    )


def _make_image() -> Image.Image:
    return Image.new("RGB", (120, 80), "white")


def _make_guess(
    x: float,
    y: float,
    *,
    step1_xy: tuple[float, float] | None = None,
    disagreement_px: float = 0.0,
    local_xy: tuple[float, float] = (0.5, 0.5),
    min_top3_mass: float | None = 1.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> dict:
    return {
        "step1_page_xy": step1_xy or (x, y),
        "page_xy": (x, y),
        "crop_side_px": 100.0,
        "local_xy": local_xy,
        "clamped_edges": {
            "left": False,
            "top": False,
            "right": False,
            "bottom": False,
        },
        "disagreement_px": disagreement_px,
        "min_top3_mass": min_top3_mass,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
