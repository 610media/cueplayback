"""Live media info: file metadata plus real-time decoder / CPU status."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFormLayout, QLabel, QVBoxLayout, QWidget

from cueplayback.core.cue_model import Cue, format_timecode


class CpuMeter:
    """Process CPU usage as % of total machine capacity (cheap: two clock reads)."""

    def __init__(self) -> None:
        self._wall = time.monotonic()
        self._cpu = time.process_time()
        self._cores = os.cpu_count() or 1

    def sample(self) -> float:
        wall, cpu = time.monotonic(), time.process_time()
        dw, dc = wall - self._wall, cpu - self._cpu
        self._wall, self._cpu = wall, cpu
        return 0.0 if dw <= 0 else max(0.0, 100.0 * dc / dw / self._cores)


def _fmt_bitrate(bps: Any) -> str:
    try:
        v = float(bps)
    except (TypeError, ValueError):
        return "—"
    return f"{v / 1e6:.1f} Mb/s" if v >= 1e6 else f"{v / 1e3:.0f} kb/s"


class MediaInfoPanel(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._labels: dict[str, QLabel] = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        title = QLabel("FILE")
        title.setObjectName("sectionTitle")
        lay.addWidget(title)
        lay.addLayout(self._form(["Cue", "File", "Duration", "Video", "Resolution", "Pixel format",
                                  "Color", "Audio", "Bitrate"]))
        title2 = QLabel("LIVE")
        title2.setObjectName("sectionTitle")
        lay.addSpacing(8)
        lay.addWidget(title2)
        lay.addLayout(self._form(["Status", "Decode", "Output fps", "Dropped frames", "Live color",
                                  "Live audio", "CuePlayback CPU"]))
        lay.addStretch(1)
        self.cpu = CpuMeter()

    def _form(self, names: list[str]) -> QFormLayout:
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(12)
        for name in names:
            val = QLabel("—")
            val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self._labels[name] = val
            form.addRow(name, val)
        return form

    def _set(self, name: str, text: str) -> None:
        lbl = self._labels[name]
        if lbl.text() != text:
            lbl.setText(text)

    def update_info(self, cue: Cue | None, stats: dict[str, Any] | None, on_air: bool) -> None:
        cpu = self.cpu.sample()
        self._set("CuePlayback CPU", f"{cpu:.1f} % of all cores")
        if cue is None:
            for name in self._labels:
                if name != "CuePlayback CPU":
                    self._set(name, "—")
            self._set("Cue", "No cue selected")
            return
        m = cue.media
        self._set("Cue", f"{cue.name}  ({cue.cue_type.label})")
        self._set("File", Path(cue.media_path).name if cue.media_path else "—")
        self._set("Duration", format_timecode(m.duration) if m.duration else "—")
        self._set("Video", m.video_codec or "—")
        res = m.resolution or "—"
        if m.fps:
            res += f"  @ {m.fps:.3f} fps"
        self._set("Resolution", res)
        self._set("Pixel format", m.pix_fmt or "—")
        self._set("Color", m.color_description or "—")
        self._set("Audio", m.audio_description or "—")
        self._set("Bitrate", _fmt_bitrate(m.bit_rate) if m.bit_rate else "—")

        if not stats:
            self._set("Status", "On air" if on_air else "Not playing")
            for name in ("Decode", "Output fps", "Dropped frames", "Live color", "Live audio"):
                self._set(name, "—")
            return
        self._set("Status", f"On air · deck {stats['deck']} · speed {stats['speed'] * 100:.0f} %")
        hw = stats.get("hwdec") or ""
        self._set("Decode", f"GPU hardware ({hw})" if hw and hw != "no" else "CPU software decode")
        fps = stats.get("fps")
        self._set("Output fps", f"{fps:.2f}" if isinstance(fps, (int, float)) else "—")
        drops, ddrops = stats.get("drops") or 0, stats.get("decoder_drops") or 0
        self._set("Dropped frames", f"{drops} output · {ddrops} decoder" + ("  ⚠" if drops or ddrops else "  ✔"))
        color = " / ".join(str(v) for v in (stats.get("pixelformat"), stats.get("colormatrix"),
                                            stats.get("primaries"), stats.get("gamma")) if v)
        self._set("Live color", color or "—")
        sr, ch = stats.get("samplerate"), stats.get("channels")
        self._set("Live audio", f"{ch} ch · {sr / 1000:g} kHz" if sr and ch else "—")
