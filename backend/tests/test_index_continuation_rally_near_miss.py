"""Index continuation rally — explosion_near_miss waiver for ATM/ITM CE/PE."""

from types import SimpleNamespace
from unittest.mock import patch

from app.config import Settings
from app.engines.index_continuation_rally_near_miss import (
    index_continuation_rally_elite_chase_waive_active,
    index_continuation_rally_near_miss_waive,
    index_continuation_rally_premium_bypass_active,
    index_continuation_rally_premium_ok,
)
from app.models.schemas import Side


def _snap(spot: float = 82_000.0, atm: float = 82_000.0):
    chart = SimpleNamespace(
        momentum5Pct=0.15,
        macdHistogram=0.02,
        direction="BULLISH",
        candleBias="BULLISH",
    )
    return SimpleNamespace(
        symbol="SENSEX",
        spot=spot,
        atmStrike=atm,
        spotChart=chart,
        dataAvailable=True,
    )


def test_premium_ok_band_18_to_600():
    s = Settings()
    assert index_continuation_rally_premium_ok(55.0, settings=s)
    assert index_continuation_rally_premium_ok(205.0, settings=s)
    assert index_continuation_rally_premium_ok(600.0, settings=s)
    assert not index_continuation_rally_premium_ok(17.0, settings=s)
    assert not index_continuation_rally_premium_ok(601.0, settings=s)


@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_sensex_ce_waives_atm_itm_in_continuation_band(mock_lift):
    s = Settings(index_continuation_rally_near_miss_enabled=True)
    snap = _snap()
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 81_900.0,
        "premium": 150.0,
        "explosionScore": 90.0,
    }
    assert index_continuation_rally_near_miss_waive(
        alert, snap=snap, settings=s,
    )
    assert alert.get("indexContinuationRallyNearMissWaive") is True
    mock_lift.assert_called_once()


@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_atm_allowed_itm_or_atm_only(mock_lift):
    s = Settings(index_continuation_rally_allow_otm=False)
    snap = _snap(spot=82_000.0, atm=82_000.0)
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 82_000.0,
        "premium": 200.0,
        "explosionScore": 90.0,
    }
    assert index_continuation_rally_near_miss_waive(
        alert, snap=snap, settings=s,
    )


@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_otm_rejected_when_allow_otm_false(mock_lift):
    s = Settings(index_continuation_rally_allow_otm=False)
    snap = _snap()
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 82_500.0,
        "premium": 80.0,
        "explosionScore": 90.0,
    }
    assert not index_continuation_rally_near_miss_waive(
        alert, snap=snap, settings=s,
    )


@patch("app.engines.pe_slide_breakdown_timing.pe_slide_breakdown_ready", return_value=(True, "ok", {}))
def test_pe_mirror_put_waive(mock_slide):
    s = Settings()
    snap = _snap(spot=25_100.0, atm=25_100.0)
    snap.symbol = "NIFTY"
    alert = {
        "symbol": "NIFTY",
        "side": "PUT",
        "tier": "BUILDING",
        "strike": 25_200.0,
        "premium": 120.0,
        "explosionScore": 40.0,
    }
    assert index_continuation_rally_near_miss_waive(
        alert, snap=snap, settings=s,
    )


@patch(
    "app.engines.index_continuation_rally_near_miss.index_continuation_rally_near_miss_waive"
)
def test_explosion_near_miss_waive_calls_index_continuation(mock_cont):
    from app.engines.rally_capture import explosion_near_miss_waive

    mock_cont.return_value = True
    snap = _snap()
    alert = {"tier": "ELITE", "side": "CALL", "symbol": "SENSEX"}
    with patch("app.engines.rally_capture.near_strike_armed_near_miss_waive", return_value=False), patch(
        "app.engines.rally_capture.armed_base_pad_near_miss_waive", return_value=False
    ):
        assert explosion_near_miss_waive(alert, snap=snap) is True
    mock_cont.assert_called_once()


@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_premium_bypass_active_stamps_and_reuses_flag(mock_lift):
    s = Settings()
    snap = _snap()
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 81_900.0,
        "premium": 180.0,
        "explosionScore": 90.0,
    }
    assert index_continuation_rally_premium_bypass_active(
        alert, snap, settings=s,
    )
    assert alert.get("indexContinuationRallyNearMissWaive")
    assert index_continuation_rally_premium_bypass_active(
        alert, snap, settings=s,
    )


@patch("app.engines.chop_day_guards.in_momentum_rally_window", return_value=True)
@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_momentum_ignition_waives_live_v3_negative(mock_lift, _momentum_window):
    s = Settings()
    snap = _snap()
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 82_000.0,
        "premium": 95.0,
        "explosionScore": 90.0,
        "volumeAwaken": True,
        "velocity3s": -0.4,
        "velocity9s": 0.6,
    }
    assert index_continuation_rally_near_miss_waive(
        alert,
        snap=snap,
        readiness_reason="first_lift_live_velocity_negative",
        settings=s,
    )
    assert alert.get("indexContinuationRallyNearMissWaive") is True


@patch("app.engines.chop_day_guards.in_momentum_rally_window", return_value=True)
@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_momentum_ignition_rejects_without_volume_signal(mock_lift, _momentum_window):
    s = Settings()
    snap = _snap()
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 82_000.0,
        "premium": 95.0,
        "explosionScore": 90.0,
        "velocity3s": -0.4,
        "velocity9s": 0.0,
    }
    assert not index_continuation_rally_near_miss_waive(
        alert,
        snap=snap,
        readiness_reason="first_lift_live_velocity_negative",
        settings=s,
    )


@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_explosion_near_miss_waive_mid_rip_not_hard_blocked(mock_lift):
    """Afternoon mid-rip coil must not block index continuation near-miss waiver."""
    from app.engines.rally_capture import explosion_near_miss_waive

    s = Settings()
    snap = _snap()
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 82_000.0,
        "premium": 220.0,
        "explosionScore": 88.0,
    }
    assert explosion_near_miss_waive(
        alert,
        snap=snap,
        readiness_reason="mid_rip_armed_coil_rejected",
        settings=s,
    )
    assert alert.get("indexContinuationRallyNearMissWaive") is True


@patch("app.engines.chop_day_guards.in_momentum_rally_window", return_value=True)
@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_explosion_near_miss_live_v3_ignition(mock_lift, _win):
    from app.engines.rally_capture import explosion_near_miss_waive

    s = Settings()
    snap = _snap()
    alert = {
        "symbol": "SENSEX",
        "side": "CALL",
        "tier": "ELITE",
        "strike": 82_000.0,
        "premium": 120.0,
        "explosionScore": 88.0,
        "volumeAwaken": True,
        "velocity3s": -0.2,
        "velocity9s": 1.1,
    }
    assert explosion_near_miss_waive(
        alert,
        snap=snap,
        readiness_reason="first_lift_live_velocity_negative",
        settings=s,
    )


def test_elite_chase_waive_requires_stamp_and_chop_rally_atm():
    s = Settings()
    snap = _snap(spot=82_100.0, atm=82_100.0)
    ev = {
        "symbol": "SENSEX",
        "side": "CALL",
        "strike": 82_100.0,
        "premium": 220.0,
        "indexContinuationRallyNearMissWaive": True,
    }
    assert index_continuation_rally_elite_chase_waive_active(
        ev, day_mode="CHOP + RALLY", settings=s, snap=snap,
    )
    assert not index_continuation_rally_elite_chase_waive_active(
        {**ev, "strike": 81_900.0}, day_mode="CHOP + RALLY", settings=s, snap=snap,
    )
    assert not index_continuation_rally_elite_chase_waive_active(
        ev, day_mode="CHOP", settings=s, snap=snap,
    )


def test_elite_chase_waive_pe_atm_chop_rally():
    s = Settings()
    snap = _snap(spot=82_000.0, atm=82_000.0)
    ev = {
        "symbol": "SENSEX",
        "side": "PUT",
        "strike": 82_000.0,
        "premium": 180.0,
        "indexContinuationRallyNearMissWaive": True,
    }
    assert index_continuation_rally_elite_chase_waive_active(
        ev, day_mode="MOMENTUM RALLY", settings=s, snap=snap,
    )

# ---- direct-eval chase waiver (clean ELITE breakout, no near-miss stamp) — default OFF


def _clean_ev(side: str, strike: float, premium: float) -> dict:
    # No indexContinuationRallyNearMissWaive stamp (Dec 04 NIFTY 25800 CE class).
    return {
        "symbol": "SENSEX", "side": side, "tier": "ELITE",
        "strike": strike, "premium": premium, "explosionScore": 100.0,
    }


def test_direct_eval_default_off():
    assert Settings().index_continuation_rally_elite_chase_direct_eval_enabled is False


@patch("app.engines.pe_slide_breakdown_timing.pe_slide_breakdown_ready", return_value=(True, "ok", {}))
@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_unstamped_never_waives_when_off(mock_lift, mock_slide):
    s = Settings()
    snap = _snap(spot=82_100.0, atm=82_100.0)
    for side in ("CALL", "PUT"):
        assert not index_continuation_rally_elite_chase_waive_active(
            _clean_ev(side, 82_100.0, 200.0), day_mode="CHOP + RALLY", settings=s, snap=snap,
        )
    mock_lift.assert_not_called()
    mock_slide.assert_not_called()


@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_direct_eval_on_waives_ce_rally_atm(mock_lift):
    s = Settings(index_continuation_rally_elite_chase_direct_eval_enabled=True)
    snap = _snap(spot=82_100.0, atm=82_100.0)
    ev = _clean_ev("CALL", 82_100.0, 200.0)
    assert index_continuation_rally_elite_chase_waive_active(
        ev, day_mode="CHOP + RALLY", settings=s, snap=snap,
    )
    assert "indexContinuationRallyNearMissWaive" not in ev  # evaluated on a copy
    mock_lift.assert_called_once()


@patch("app.engines.pe_slide_breakdown_timing.pe_slide_breakdown_ready", return_value=(True, "ok", {}))
def test_direct_eval_on_waives_pe_slide_atm(mock_slide):
    s = Settings(index_continuation_rally_elite_chase_direct_eval_enabled=True)
    snap = _snap(spot=82_000.0, atm=82_000.0)
    assert index_continuation_rally_elite_chase_waive_active(
        _clean_ev("PUT", 82_000.0, 180.0), day_mode="MOMENTUM RALLY", settings=s, snap=snap,
    )
    mock_slide.assert_called_once()


@patch("app.engines.chart_structure_entry.index_continuation_chart_structure_ok", return_value=(False, {}))
@patch("app.engines.pe_slide_breakdown_timing.pe_slide_breakdown_ready", return_value=(False, "no", {}))
@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(False, "no", {}))
def test_direct_eval_on_requires_index_leg(mock_lift, mock_slide, _chart):
    s = Settings(index_continuation_rally_elite_chase_direct_eval_enabled=True)
    snap = _snap(spot=82_100.0, atm=82_100.0)
    for side in ("CALL", "PUT"):
        assert not index_continuation_rally_elite_chase_waive_active(
            _clean_ev(side, 82_100.0, 200.0), day_mode="CHOP + RALLY", settings=s, snap=snap,
        )


@patch("app.engines.pe_slide_breakdown_timing.pe_slide_breakdown_ready", return_value=(True, "ok", {}))
@patch("app.engines.ce_rally_lift_timing.ce_rally_lift_ready", return_value=(True, "ok", {}))
def test_direct_eval_on_keeps_day_mode_and_atm_limits(mock_lift, mock_slide):
    s = Settings(index_continuation_rally_elite_chase_direct_eval_enabled=True)
    snap = _snap(spot=82_100.0, atm=82_100.0)
    for side in ("CALL", "PUT"):
        assert not index_continuation_rally_elite_chase_waive_active(
            _clean_ev(side, 82_100.0, 200.0), day_mode="CHOP", settings=s, snap=snap,
        )
    # one strike ITM: index-continuation allows it, but the chase waiver stays ATM-only
    assert not index_continuation_rally_elite_chase_waive_active(
        _clean_ev("CALL", 82_000.0, 260.0), day_mode="CHOP + RALLY", settings=s, snap=snap,
    )
    assert not index_continuation_rally_elite_chase_waive_active(
        _clean_ev("PUT", 82_200.0, 260.0), day_mode="CHOP + RALLY", settings=s, snap=snap,
    )
