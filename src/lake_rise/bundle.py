"""The normalized input bundle: the predictor's only input. Built identically by
the fixture source, the (future) live HA source, and the simulator, so every code
path exercises the same pure predictor (spec 6)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from .artifact import StopLogSetting


class ScenarioRain(BaseModel):
    """One rainfall scenario over the forecast horizon (hourly inches)."""
    name: str                       # "low" | "median" | "high"
    hourly_in: list[float]


class SpinupState(BaseModel):
    """The watershed's internal state at ``as_of``, already spun up by the caller (the live
    source replays the archived true rain -- ``antecedent.replay_subsurface``). Lake elevation
    is not part of it: the predictor always starts from the measured gauge."""
    sm_in: float
    s_if_in: float
    s_agw_in: float
    lag_pipe_cfs: list[float]       # in-flight interflow, oldest first
    canopy_remaining_in: float
    hours_since_rain: float
    # Deep-zone storage; None (a state saved before the deep zone existed) starts it full.
    s_dz_in: float | None = None
    source: str = "archive_replay"
    history_days: float | None = None
    # The factor the groundwater store was scaled by to match the lake's measured water balance
    # (``antecedent.assimilate_baseflow``); None when the pure replay stands.
    baseflow_scale: float | None = None


class InputBundle(BaseModel):
    """Everything the predictor needs, in model units (absolute ft, inches, hourly)."""
    as_of: datetime
    current_elevation_abs_ft: float
    # Main / aux stop-log counts and the operator's main-blocked switch.
    stop_logs: StopLogSetting
    stop_logs_is_default: bool = False   # seasonal default, not the helpers' values

    # Trailing observed hourly rainfall (oldest -> newest), ending at ``as_of``.
    trailing_rainfall_in: list[float] = Field(default_factory=list)

    # Forecast scenarios (low / median / high), each hourly from ``as_of`` forward.
    forecast_scenarios: list[ScenarioRain] = Field(default_factory=list)
    # Calibrated ensemble members' hourly rain (``scenarios.ensemble_members``). When present
    # they drive the forecast: every member is run, and low/median/high and the crossing
    # probabilities come from the spread of their peaks instead of ``forecast_scenarios``.
    ensemble_members: list[ScenarioRain] = Field(default_factory=list)
    ensemble_cycle: datetime | None = None      # the ensemble run's cycle time

    # Optional explicit starting model state (used by the simulator); None -> spin up / seasonal.
    initial_sm_in: float | None = None
    initial_s_if_in: float = 0.0

    # Optional full spun-up state from recorded history (live source). When set (and no
    # simulator initial_sm_in), the predictor starts from it instead of re-running the short
    # seasonal-seed hindcast over trailing_rainfall_in.
    spinup_state: SpinupState | None = None

    # Degraded-rain signal (spec 2.2): the trailing rainfall record is sparse/gappy
    # (recorder outage) or the forecast rain is missing. Gappy rain biases the hindcast dry,
    # so when this is set the predictor floors the spun-up SM/AGW at the month's
    # climatological seed (#4) and the result is flagged not-fresh.
    rainfall_has_gaps: bool = False
    # The live lake gauge is stale or has no valid water-surface reading. The result is
    # flagged not-fresh, but the watershed state is left alone: it is replayed from rain and
    # doesn't use the lake level (2026-11-30, when the degraded laser kept flooring it).
    lake_gauge_degraded: bool = False

    @property
    def horizon_hours(self) -> int:
        runs = self.forecast_scenarios + self.ensemble_members
        return max((len(s.hourly_in) for s in runs), default=0)
