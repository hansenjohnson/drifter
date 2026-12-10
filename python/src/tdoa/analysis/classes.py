"""Registry of sound classes: what each kind of sound is, how to detect it, and how to time it.

One place for everything that used to be hard-wired around "upcall" and "transient": the detector and its
default parameters, the colour used in plots and the GUI, the band and correlation window for TDOA, and the
label vocabulary for reviewing detections (`LABELS`: every class plus "noise" and "unsure").

Classes without a detector are label-only for now: reviewers can say "this transient is a gunshot", which
becomes the training data for that class's detector later (docs/sound-classes-plan.md).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any, Callable

from .detect import TransientParams, UpcallParams, detect_transients, detect_upcalls


@dataclass(frozen=True)
class SoundClass:
    name: str                                  # id used in CSVs and on the command line
    label: str                                 # for people
    color: str                                 # plots and GUI boxes
    band: tuple[float, float]                  # Hz: where the sound's energy is, for TDOA and SNR
    tdoa_pre_s: float                          # correlation window: this much before the earliest onset ...
    tdoa_post_s: float                         # ... to this much after the latest onset
    detector: Callable | None = None           # (x, fs, params) -> list[Detection]; None = label-only
    params_type: type | None = None            # default parameters dataclass for the detector
    threshold_field: str | None = None         # the params field the GUI exposes as "threshold"
    threshold_range: tuple[float, float] = (0.0, 100.0)
    threshold_suffix: str = ""
    tdoa_method: str = "whiten"                # tdoa.analysis.xcorr method (cc when there is no noise stretch)
    train: bool = False                        # repeats at short intervals: matching needs the timing pattern
    match_slack_s: float = 0.3                 # onset jitter allowed when matching across drifters (associate)
    description: str = ""

    @property
    def has_detector(self) -> bool:
        return self.detector is not None

    def default_params(self) -> Any:
        return self.params_type() if self.params_type else None

    def detect(self, x, fs, params=None) -> list:
        if self.detector is None:
            raise ValueError(f"sound class {self.name!r} has no detector yet (label only)")
        return self.detector(x, fs, params if params is not None else self.default_params())


_CLASSES = (
    SoundClass("upcall", "Upcall", "#00e5ff", (50.0, 300.0), 0.3, 1.5,
               detect_upcalls, UpcallParams, "threshold", (0.0, 50.0),
               description="North Atlantic right whale upcall: ~50-100 Hz rising to ~150-250 Hz over ~1 s"),
    SoundClass("transient", "Transient", "#ff4081", (100.0, 5000.0), 0.05, 0.15,
               detect_transients, TransientParams, "threshold_db", (0.0, 80.0), " dB", match_slack_s=0.05,
               description="any short broadband sound above the noise floor (knocks, gunshots, clicks, ...)"),
    SoundClass("gunshot", "Gunshot", "#ffea00", (80.0, 8000.0), 0.05, 0.15, match_slack_s=0.05,
               description="right whale gunshot: loud ~10-30 ms broadband pulse"),
    SoundClass("rw_tonal", "RW tonal", "#76ff03", (50.0, 500.0), 0.3, 2.5,
               description="other right whale tonal calls: moans, downsweeps, warbles, screams"),
    SoundClass("humpback", "Humpback", "#e040fb", (100.0, 4000.0), 0.3, 3.0,
               description="humpback song units and social sounds"),
    SoundClass("fin", "Fin 20 Hz", "#ff9100", (15.0, 35.0), 0.5, 1.5, match_slack_s=0.5, description="fin whale 20 Hz pulse"),
    SoundClass("sperm_click", "Sperm click", "#b388ff", (2000.0, 20000.0), 0.01, 0.05, train=True, match_slack_s=0.01,
               description="sperm whale echolocation click (in trains 0.5-2 s apart)"),
    SoundClass("vessel", "Vessel", "#9e9e9e", (20.0, 5000.0), 1.0, 5.0,
               description="vessel noise: engine tonals, propeller cavitation, gear changes"),
    SoundClass("other_bio", "Other bio", "#ffffff", (50.0, 10000.0), 0.3, 2.0,
               description="another biological sound worth keeping (seal, dolphin, fish, unknown whale)"),
)

REGISTRY: dict[str, SoundClass] = {c.name: c for c in _CLASSES}
NOISE, UNSURE = "noise", "unsure"
LABELS: tuple[str, ...] = (*REGISTRY, NOISE, UNSURE)   # what a reviewer can call a detection


def get(name: str) -> SoundClass:
    try:
        return REGISTRY[name]
    except KeyError:
        raise KeyError(f"unknown sound class {name!r}; known: {', '.join(REGISTRY)}") from None


def detectors() -> list[str]:
    """Names of the classes that have a detector, in registry order."""
    return [c.name for c in _CLASSES if c.has_detector]


def color(name: str, default: str = "#ffffff") -> str:
    c = REGISTRY.get(name)
    return c.color if c else default


def set_param(params: Any, field: str, value: str) -> Any:
    """Copy of a params dataclass with one field set from a string, converted to the field's current type."""
    current = getattr(params, field, dataclasses.MISSING)
    if current is dataclasses.MISSING or field not in {f.name for f in dataclasses.fields(params)}:
        raise ValueError(f"{type(params).__name__} has no field {field!r}")
    if isinstance(current, bool):
        v: Any = value.strip().lower() in ("1", "true", "yes", "on")
    elif isinstance(current, (int, float, str)):
        v = type(current)(value)
    else:
        raise ValueError(f"{type(params).__name__}.{field} can't be set from the command line")
    return dataclasses.replace(params, **{field: v})


def parse_param(spec: str, params: dict[str, Any]) -> dict[str, Any]:
    """Apply 'kind.field=value' (e.g. 'upcall.threshold=6') to a {kind: params} dict; returns the new dict."""
    try:
        key, value = spec.split("=", 1)
        kind, field = key.strip().split(".", 1)
    except ValueError:
        raise ValueError(f"expected kind.field=value, got {spec!r}") from None
    cls = get(kind)
    if not cls.has_detector:
        raise ValueError(f"sound class {kind!r} has no detector, so no parameters")
    out = dict(params)
    out[kind] = set_param(out.get(kind) or cls.default_params(), field.strip(), value.strip())
    return out
