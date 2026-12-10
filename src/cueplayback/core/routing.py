"""Where every playback group appears on every output (pure Python, no Qt / GL).

Three group modes (see ``GroupMode``):

* **Composite** - all groups are layered on one output (the composite output) in
  stacking order, each scaled/positioned by its ``rect`` (fractions of the output),
  e.g. a picture-in-picture group over a full-frame background group.
* **Canvas / Mosaic** - groups are placed on a large pixel canvas (``canvas_rect``)
  and the canvas is cut into *slices*, each shown full-frame on one output
  (e.g. a 3840x1080 canvas over two 1920x1080 projectors).
* **Multi-Out** - each group plays full-frame on its own output.

A cue's ``output_override`` sends it to that output instead of where its group goes
(in Composite mode it keeps its group's position/scale there; otherwise full frame).

Each group's decks are rendered once into a texture of ``frame_size()`` pixels; the
compositor of each output then draws ``DrawItem`` rectangles that sample regions of
those textures. Coordinates are top-left origin; ``src`` boxes are fractions of the
group frame.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cueplayback.core.cue_model import BlendMode, Cue, GroupMode, PlaybackGroup, Show
from cueplayback.core.decklink import DeckLinkConfig

DEFAULT_OUTPUT_SIZE = (1920, 1080)
MAX_FRAME_SIDE = 8192
MIN_FRAME_SIDE = 16


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float

    @property
    def empty(self) -> bool:
        return self.w <= 1e-9 or self.h <= 1e-9

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    def intersect(self, other: "Box") -> "Box":
        x0, y0 = max(self.x, other.x), max(self.y, other.y)
        x1, y1 = min(self.right, other.right), min(self.bottom, other.bottom)
        return Box(x0, y0, max(0.0, x1 - x0), max(0.0, y1 - y0))

    def rounded(self, nd: int = 4) -> tuple[float, float, float, float]:
        return (round(self.x, nd), round(self.y, nd), round(self.w, nd), round(self.h, nd))


UNIT = Box(0.0, 0.0, 1.0, 1.0)


@dataclass(frozen=True)
class Placement:
    """Draw ``src`` (fractions of the group frame) into ``dst`` (output pixels)."""

    dst: Box
    src: Box = UNIT


@dataclass
class DrawItem:
    deck: str | None  # deck key whose texture is sampled; None = solid colour
    dst: Box
    src: Box
    alpha: float
    blend: BlendMode = BlendMode.NORMAL
    color: tuple[float, float, float] | None = None  # solid fill (dip to white)
    group_id: int = 0


@dataclass
class LayerSpec:
    """One visible deck of a group (from the engine)."""

    deck: str
    cue: Cue
    alpha: float
    clip: tuple[str, float] | None = None  # wipe: (anchor side, visible fraction)


@dataclass
class GroupFrame:
    """Everything the compositor needs to draw one group."""

    group: PlaybackGroup
    layers: list[LayerSpec] = field(default_factory=list)
    white: float = 0.0  # dip-to-white overlay level
    white_cue: Cue | None = None  # cue whose placement the white covers


# --------------------------------------------------------------------------- #
# Placement rules
# --------------------------------------------------------------------------- #
def _override(show: Show, cue: Cue | None) -> str | None:
    if cue is not None and cue.output_override and show.output(cue.output_override):
        return cue.output_override
    return None


def placements(show: Show, group: PlaybackGroup, cue: Cue | None, output_id: str,
               out_w: float, out_h: float) -> list[Placement]:
    """Where ``group`` (playing ``cue``) appears on ``output_id`` of ``out_w`` x ``out_h`` px."""
    override = _override(show, cue)
    mode = show.group_mode
    if mode is GroupMode.COMPOSITE:
        target = override or show.composite_output_id
        if output_id != target:
            return []
        r = group.rect
        dst = Box(r.x * out_w, r.y * out_h, r.w * out_w, r.h * out_h)
        return [Placement(dst)]
    if override is not None:  # Multi-Out / Canvas: overridden cues go full-frame
        return [Placement(Box(0, 0, out_w, out_h))] if output_id == override else []
    if mode is GroupMode.MULTI_OUT:
        if output_id != show.group_output_id(group):
            return []
        return [Placement(Box(0, 0, out_w, out_h))]

    # Canvas / Mosaic
    gr = group_canvas_box(show, group)
    result = []
    for sl in show.effective_slices():
        if sl.output_id != output_id:
            continue
        sbox = Box(sl.rect.x, sl.rect.y, sl.rect.w, sl.rect.h)
        inter = gr.intersect(sbox)
        if inter.empty:
            continue
        sx, sy = out_w / sbox.w, out_h / sbox.h
        dst = Box((inter.x - sbox.x) * sx, (inter.y - sbox.y) * sy, inter.w * sx, inter.h * sy)
        src = Box((inter.x - gr.x) / gr.w, (inter.y - gr.y) / gr.h, inter.w / gr.w, inter.h / gr.h)
        result.append(Placement(dst, src))
    return result


def group_canvas_box(show: Show, group: PlaybackGroup) -> Box:
    cr = group.canvas_rect
    if cr is None:
        return Box(0, 0, show.canvas_width, show.canvas_height)
    return Box(cr.x, cr.y, cr.w, cr.h)


def frame_size(show: Show, group: PlaybackGroup, cue: Cue | None,
               output_sizes: dict[str, tuple[int, int]]) -> tuple[int, int]:
    """Pixel size to render ``group``'s decks at, so no output upscales them."""
    def size_of(oid: str) -> tuple[int, int]:
        return output_sizes.get(oid, DEFAULT_OUTPUT_SIZE)

    override = _override(show, cue)
    mode = show.group_mode
    if mode is GroupMode.COMPOSITE:
        w, h = size_of(override or show.composite_output_id)
        w, h = w * group.rect.w, h * group.rect.h
    elif override is not None:
        w, h = size_of(override)
    elif mode is GroupMode.MULTI_OUT:
        w, h = size_of(show.group_output_id(group))
    else:
        gr = group_canvas_box(show, group)
        # Render at the highest density any slice shows it (slices may be scaled).
        density = 1.0
        for sl in show.effective_slices():
            if gr.intersect(Box(sl.rect.x, sl.rect.y, sl.rect.w, sl.rect.h)).empty:
                continue
            ow, oh = size_of(sl.output_id)
            density = max(density, ow / sl.rect.w, oh / sl.rect.h)
        w, h = gr.w * density, gr.h * density
    scale = min(1.0, MAX_FRAME_SIDE / max(w, h, 1))
    return (max(MIN_FRAME_SIDE, round(w * scale)), max(MIN_FRAME_SIDE, round(h * scale)))


def clip_placement(p: Placement, region: Box) -> Placement | None:
    """Restrict a placement to ``region`` (fractions of the group frame), e.g. a wipe."""
    vis = p.src.intersect(region)
    if vis.empty:
        return None
    fx = p.dst.w / p.src.w
    fy = p.dst.h / p.src.h
    dst = Box(p.dst.x + (vis.x - p.src.x) * fx, p.dst.y + (vis.y - p.src.y) * fy, vis.w * fx, vis.h * fy)
    return Placement(dst, vis)


def wipe_region(anchor: str, fraction: float) -> Box:
    f = max(0.0, min(1.0, fraction))
    return Box(0.0, 0.0, f, 1.0) if anchor == "left" else Box(1.0 - f, 0.0, f, 1.0)


# --------------------------------------------------------------------------- #
# Draw lists
# --------------------------------------------------------------------------- #
def build_draw_list(show: Show, frames: list[GroupFrame], output_id: str,
                    out_w: float, out_h: float) -> list[DrawItem]:
    """Bottom-to-top draw items for one output."""
    items: list[DrawItem] = []
    for frame in sorted(frames, key=lambda f: f.group.stack_order):
        g = frame.group
        for layer in frame.layers:
            alpha = layer.alpha * g.opacity
            if alpha <= 0.001:
                continue
            for p in placements(show, g, layer.cue, output_id, out_w, out_h):
                if layer.clip is not None:
                    p = clip_placement(p, wipe_region(*layer.clip))
                    if p is None:
                        continue
                items.append(DrawItem(layer.deck, p.dst, p.src, alpha, g.blend, group_id=g.id))
        if frame.white > 0.001:
            for p in placements(show, g, frame.white_cue, output_id, out_w, out_h):
                items.append(DrawItem(None, p.dst, p.src, frame.white, BlendMode.NORMAL,
                                      color=(1.0, 1.0, 1.0), group_id=g.id))
    return items


def outputs_showing(show: Show, group: PlaybackGroup, cue: Cue | None,
                    output_sizes: dict[str, tuple[int, int]]) -> list[str]:
    """Output ids on which ``group`` (playing ``cue``) is visible."""
    found = []
    for o in show.outputs:
        w, h = output_sizes.get(o.id, DEFAULT_OUTPUT_SIZE)
        if placements(show, group, cue, o.id, w, h):
            found.append(o.id)
    return found


def auto_slices(show: Show, columns: int | None = None) -> None:
    """Split the canvas evenly, left to right, across the show's outputs."""
    from cueplayback.core.cue_model import CanvasSlice, PixelRect  # noqa: PLC0415

    outs = show.outputs[: columns or len(show.outputs)]
    n = max(1, len(outs))
    w = show.canvas_width // n
    show.canvas_slices = [
        CanvasSlice(o.id, PixelRect(i * w, 0, show.canvas_width - i * w if i == n - 1 else w, show.canvas_height))
        for i, o in enumerate(outs)
    ]


# --------------------------------------------------------------------------- #
# Broadcast playout hook (Phase 4)
# --------------------------------------------------------------------------- #
def decklink_outputs(show: Show) -> list[tuple[str, "DeckLinkConfig"]]:
    """``(output id, config)`` for outputs that should also play out via DeckLink."""
    return [(o.id, o.decklink) for o in show.outputs if o.decklink.enabled]

