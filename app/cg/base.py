from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ActiveCgLayer:
    id: int
    name: str
    cg_type: str  # logo | lower_third | ticker | clock | breaking_news | html_custom
    backend: str  # native | html_ondemand | html_live
    layer_index: int
    position_x: int
    position_y: int
    width: int
    height: int
    config: dict[str, Any] = field(default_factory=dict)
    animation: dict[str, Any] = field(default_factory=dict)
    cached_asset_path: str | None = None
    is_visible: bool = False


class CgBackend(Protocol):
    name: str

    def apply_layers(self, layers: list[ActiveCgLayer], width: int, height: int) -> None:
        ...

    def clear(self) -> None:
        ...
