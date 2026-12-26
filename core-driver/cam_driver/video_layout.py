"""Where the rows of a raw frame are, and what its colours mean.

From its caps alone GStreamer takes every row of a `video/x-raw` frame to be padded to a multiple of 4
bytes. Cameras send rows without padding. The two agree for most widths (any multiple of 4), which hides
the problem: at 1626 pixels, or 16-bit at 641, the frame is smaller than GStreamer expects, and the
recorder used to write blank or undecodable video while every counter said it was fine.

FrameLayout knows both sizes. It tells GStreamer about unpadded rows with a GstVideoMeta (no copy), adds or
removes padding for code on either side of it, and recognises a frame that is too short to be whole.
A GstVideoMeta only helps inside this process: GStreamer 1.28.10 discards it on the receiving end of
unixfd, and shmsink sends bytes only. So whatever leaves the process is padded.

Colorimetry (range, matrix, transfer, primaries) says how a YUV frame becomes RGB. GStreamer spells it as
text in caps ("bt709", "1:4:0:0"); the transport header carries the four numbers.
"""
from __future__ import annotations

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo

from .formats import packed_planes
from .transport import NO_COLORIMETRY


def caps_colorimetry(caps) -> str | None:
    """What `caps` say about colour, as they spell it; None when they say nothing."""
    st = caps.get_structure(0) if caps is not None and caps.get_size() > 0 else None
    return st.get_string("colorimetry") if st is not None else None


def colorimetry_numbers(text: str | None) -> tuple:
    c = GstVideo.VideoColorimetry()
    if not text or not c.from_string(text):
        return NO_COLORIMETRY
    return int(c.range), int(c.matrix), int(c.transfer), int(c.primaries)


def colorimetry_text(numbers) -> str | None:
    """The spelling GStreamer itself uses for these numbers, so that caps comparisons see the same text."""
    if not any(numbers):
        return None
    c = GstVideo.VideoColorimetry()
    c.range, c.matrix = GstVideo.VideoColorRange(numbers[0]), GstVideo.VideoColorMatrix(numbers[1])
    c.transfer, c.primaries = GstVideo.VideoTransferFunction(numbers[2]), GstVideo.VideoColorPrimaries(numbers[3])
    return c.to_string()


class FrameLayout:
    def __init__(self, fmt: str, width: int, height: int):
        self.format, self.width, self.height = fmt, int(width), int(height)
        Gst.init(None)        # a source may be built before anything else did this, and parsing caps then crashes
        caps = Gst.Caps.from_string(f"video/x-raw,format={fmt},width={self.width},height={self.height}")
        info = GstVideo.VideoInfo.new_from_caps(caps)
        n = info.finfo.n_planes
        self.size = info.size                    # with GStreamer's padding
        self.yuv = bool(info.finfo.flags & GstVideo.VideoFormatFlags.YUV)
        self._strides, self._offsets = list(info.stride)[:n], list(info.offset)[:n]
        packed = packed_planes(fmt, self.width, self.height)
        self._packed = packed if packed is not None and packed[2] != self.size else None
        self.packed_size = packed[2] if packed is not None else self.size

    def accepts(self, size: int) -> bool:
        """Can `size` bytes be one frame? A driver may hand out more than the picture, never less."""
        return size >= self.size or size == self.packed_size

    def describe(self, buf, size: int) -> None:
        """Attach the row layout to a buffer holding an unpadded frame. Nothing to say about any other."""
        if self._packed is None or size != self.packed_size:
            return
        strides, offsets, _size = self._packed
        pad = [0] * (4 - len(strides))
        GstVideo.buffer_add_video_meta_full(
            buf, GstVideo.VideoFrameFlags.NONE, GstVideo.VideoFormat.from_string(self.format),
            self.width, self.height, len(strides), offsets + pad, strides + pad)

    def pad(self, data):
        """The frame as GStreamer expects it from its caps alone. Returns `data` itself (bytes or a GstFrame)
        unless its rows are unpadded and need to be."""
        if self._packed is None or len(data) != self.packed_size:
            return data
        rows, starts, size = self._packed
        out, view = bytearray(self.size), memoryview(bytes(data))
        for i, (row, start) in enumerate(zip(rows, starts)):
            end = starts[i + 1] if i + 1 < len(starts) else size
            to, stride = self._offsets[i], self._strides[i]
            for at in range(start, end, row):
                out[to:to + row] = view[at:at + row]
                to += stride
        return bytes(out)

    def pack(self, data: bytes) -> bytes:
        """The frame without padding. Returns `data` itself when it has none."""
        if self._packed is None or len(data) == self.packed_size:
            return data
        strides, offsets, size = self._packed
        out, view = bytearray(size), memoryview(data)
        for i, (row, start) in enumerate(zip(strides, offsets)):
            end = offsets[i + 1] if i + 1 < len(offsets) else size
            src, stride = self._offsets[i], self._strides[i]
            for at in range(start, end, row):
                out[at:at + row] = view[src:src + row]
                src += stride
        return bytes(out)
