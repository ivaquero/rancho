"""Anti-corruption layer around CropForge's private and unstable surface.

CropForge is a third-party engine we do not control, and it exposes exactly the
kind of things a running system should touch *once*: a private plugin registry
(``cropforge._plugins_base``), a logging class with no supported switch to
silence it, a field-state initialiser tucked behind an underscore, and an
on-disk session layout that is an implementation detail of ``Farm.run``.

Every one of those lives here and nowhere else.  When CropForge moves a name,
this module is the single point of failure — and, more importantly, the single
point of repair.  The rest of Rancho imports the friendly wrappers below and
stays ignorant of what actually changed upstream.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Final, Protocol

import pyarrow as pa
from cropforge import Field
from cropforge._plugins_base import CropPlugin, register_crop
from cropforge.logger import StateLogger

__all__ = [
    "RUN_LOCK",
    "CropPlugin",
    "fast_state_logger",
    "init_field_state",
    "latest_session_dir",
    "quiet_state_logger",
    "register_crop",
]

#: CropForge's ``StateLogger`` resolves its Parquet log from the *process*
#: working directory, so a run must own that directory while it lasts — and the
#: logger-quieting in :func:`quiet_state_logger` is likewise process-global.
#: Both the HTTP engine and the offline ``econ`` probe take this one lock, so a
#: web run can never have its working directory yanked out from under it or,
#: worse, silently inherit a probe's quieted logger from a concurrent run.
RUN_LOCK: Final = threading.Lock()

#: ``Farm.run`` writes its partitioned Parquet log under this fixed directory,
#: relative to the *process* working directory.  The name is not configurable,
#: which is why a run has to own the working directory while it lasts.
OUTPUT_ROOT: Final = "cropforge_output"


def latest_session_dir(work_dir: Path) -> Path:
    """Return the newest session directory CropForge wrote under *work_dir*.

    ``Farm.run`` creates one timestamped session directory per call, so the run
    that just finished is the last one once the names are sorted.  A missing log
    is a broken run, not an empty one, so this raises rather than handing back a
    path that would only fail later when someone tries to read it.
    """
    sessions = sorted((work_dir / OUTPUT_ROOT).glob("*"))
    if not sessions:
        raise RuntimeError("CropForge produced no state log for this run.")
    return sessions[-1]


class PlantState(Protocol):
    """The shape of one plant inside a field state.

    Only the attributes the transplanted-seedling start touches are declared —
    enough to make :func:`init_field_state` return something checkable instead of
    ``Any`` while staying decoupled from CropForge's own (private) state classes.
    """

    lai: float
    phenological_stage: str
    custom: dict[str, object]


class FieldState(Protocol):
    """A CropForge field state: the plants a season starts from."""

    plants: list[PlantState]


def init_field_state(field_: Field, day: int = 1) -> FieldState:
    """Build the field state a season starts from, through CropForge's private seam.

    ``Field._init_field_state`` is the very hook CropForge's own
    ``prepare_next_season`` uses to seed a canopy before the first day's
    radiation; there is no public equivalent.  If that private name ever moves,
    this fails loudly with the exact name to go look for instead of silently
    growing a season from a seed.
    """
    initialise = getattr(field_, "_init_field_state", None)
    if initialise is None:
        raise RuntimeError(
            "CropForge no longer exposes Field._init_field_state; "
            "the transplanted-seedling start cannot be applied."
        )
    return initialise(day=day)


class _Unlogged(StateLogger):
    """The session logger, minus the session.

    Every ``Farm.run`` builds a partitioned Parquet dataset of the whole field
    and the market probe deletes it unread one call later.  At this field size
    encoding it costs about twelve times what the physics it records costs, plus
    the same again to delete the temporary tree, so the two methods that produce
    it are stubbed out for the run.  Everything else is inherited: the session
    directory, ``log_path`` and the terrain dump still happen, and any consumer
    of the log would simply find an empty dataset.

    This is a shortcut around CropForge's logging API, not a supported switch —
    if the probe ever needs the log back, delete this class and the guard that
    installs it.
    """

    def record(self, *args: Any, **kwargs: Any) -> None:
        return None

    def flush(self) -> None:
        return None


class _FastStateLogger(StateLogger):
    """StateLogger with the two hot spots Rancho can safely skip.

    Profile of one 26×34×200 run: ``StateLogger.record`` 16.5 % and
    ``StateLogger.flush`` 59.7 % of wall time.  Two causes:

    1. ``flush`` transposes every row into columns with a *row-major* double
       loop — 6.2 M ``list.append`` calls for 176 800 cell-days.  A column-major
       comprehension builds the identical arrays in a fraction of the time.
    2. ``record`` serialises every plant's and every soil voxel's ``custom``
       dict to JSON, yet :mod:`rancho.frames` reads only the *environment*
       table's ``custom_json`` (for ``irrigation_mm``).  The plant/soil column
       is written as ``"{}"`` so the Parquet schema — and every field the
       renderer actually consumes — stays byte-for-byte identical.

    The class lives here because it patches CropForge's private logging seam;
    no other Rancho module needs to know it exists.
    """

    def record(self, field: Any, state: Any, env: Any) -> None:
        day = state.day
        field_name = field.name

        plant_rows = self._plant_rows
        for plant in state.plants:
            plant_rows.append(
                {
                    "day": day,
                    "field_name": field_name,
                    "plant_id": plant.plant_id,
                    "row": plant.row,
                    "col": plant.col,
                    "age_days": plant.age_days,
                    "lai": plant.lai,
                    "biomass_g": plant.biomass_g,
                    "height_cm": plant.height_cm,
                    "root_depth_cm": plant.root_depth_cm,
                    "stress_index": plant.stress_index,
                    "alive": plant.alive,
                    "phenological_stage": plant.phenological_stage,
                    "model_id": plant.model_id,
                    "stage_progress": float(plant.stage_progress),
                    "disease_severity": float(plant.disease_severity),
                    "sowing_density_plants_per_m2": float(
                        getattr(plant, "sowing_density_plants_per_m2", 1.0)
                    ),
                    "custom_json": "{}",
                }
            )

        cum_grid = state.custom.get("cumulative_erosion_index_grid")
        soil_rows = self._soil_rows
        for row_list in state.soil:
            for col_list in row_list:
                for voxel in col_list:
                    cum_ei = 0.0
                    if cum_grid is not None:
                        with suppress(IndexError, TypeError):
                            cum_ei = float(cum_grid[voxel.row][voxel.col])
                    soil_rows.append(
                        {
                            "day": day,
                            "field_name": field_name,
                            "row": voxel.row,
                            "col": voxel.col,
                            "layer": voxel.layer,
                            "depth_top_cm": voxel.depth_top_cm,
                            "depth_bottom_cm": voxel.depth_bottom_cm,
                            "moisture_pct": voxel.moisture_pct,
                            "nitrogen_kg_ha": voxel.nitrogen_kg_ha,
                            "bulk_density": voxel.bulk_density,
                            "penetration_resistance": voxel.penetration_resistance,
                            "surface_runoff_mm_today": float(
                                voxel.custom.get("surface_runoff_mm_today", 0.0)
                            ),
                            "cumulative_erosion_index": cum_ei,
                            "custom_json": "{}",
                        }
                    )

        self._env_rows.append(
            {
                "day": day,
                "field_name": field_name,
                "season": getattr(env, "season", 1),
                "doy": env.doy,
                "temp_max_c": env.temp_max_c,
                "temp_min_c": env.temp_min_c,
                "temp_mean_c": env.temp_mean_c,
                "radiation_mj_m2": env.radiation_mj_m2,
                "rainfall_mm": env.rainfall_mm,
                "et0_mm": env.et0_mm,
                "wind_speed_ms": env.wind_speed_ms,
                "humidity_pct": env.humidity_pct,
                "co2_ppm": env.co2_ppm,
                "events_fired": json.dumps(state.events_fired),
                "custom_json": json.dumps(env.custom),
            }
        )

        for item in state.custom.get("machinery_events", []):
            if int(item.get("day", day)) != day:
                continue
            self._machinery_rows.append(
                {
                    "day": day,
                    "field_name": field_name,
                    "event_name": str(item.get("event_name", "machinery")),
                    "machine_type": str(item.get("machine_type", "machine")),
                    "path_json": json.dumps(item.get("path", [])),
                }
            )

        if getattr(state, "weed_grid", None):
            for row in state.weed_grid:
                for weed in row:
                    if weed is None:
                        continue
                    self._weed_rows.append(
                        {
                            "day": day,
                            "field_name": field_name,
                            "row": weed.row,
                            "col": weed.col,
                            "alive": weed.alive,
                            "lai": float(weed.lai),
                            "biomass_g": float(weed.biomass_g),
                            "species": weed.species,
                        }
                    )

    def _write_table(
        self,
        rows: list[dict[str, Any]],
        schema: pa.Schema,
        subdir: str,
        file_meta: dict[str, str],
    ) -> None:
        """Column-major transpose — same arrays, one pass per column."""
        if not rows:
            return
        import pyarrow.parquet as pq

        cols = {field.name: [row[field.name] for row in rows] for field in schema}
        table = pa.table(
            {field.name: pa.array(cols[field.name], type=field.type) for field in schema},
            schema=schema,
        )
        metadata = {
            **(table.schema.metadata or {}),
            **{k.encode(): v.encode() for k, v in file_meta.items()},
        }
        table = table.replace_schema_metadata(metadata)
        dest = self.output_dir / subdir
        dest.mkdir(parents=True, exist_ok=True)
        pq.write_to_dataset(
            table,
            root_path=str(dest),
            partition_cols=["field_name", "day"],
            compression="snappy",
            existing_data_behavior="overwrite_or_ignore",
        )


@contextmanager
def fast_state_logger() -> Generator[None]:
    """Install :class:`_FastStateLogger` for the duration of one real run."""
    import cropforge.logger as logger_module

    saved = logger_module.StateLogger
    logger_module.StateLogger = _FastStateLogger  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        logger_module.StateLogger = saved


@contextmanager
def quiet_state_logger() -> Generator[None]:
    """Install :class:`_Unlogged` where ``Farm.run`` imports ``StateLogger`` from.

    The patch is on the module attribute, not the class, so it only lives for the
    duration of the block and is restored on the way out — even if the run raises.
    """
    import cropforge.logger as logger_module

    saved = logger_module.StateLogger
    logger_module.StateLogger = _Unlogged  # ty: ignore[invalid-assignment] - the patch
    try:
        yield
    finally:
        logger_module.StateLogger = saved
