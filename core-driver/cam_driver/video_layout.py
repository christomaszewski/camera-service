"""Where the rows of a raw frame are.

From its caps alone GStreamer takes every row of a `video/x-raw` frame to be padded to a multiple of 4
bytes. Cameras send rows without padding. The two agree for most widths (any multiple of 4), which hides
the problem: at 1626 pixels, or 16-bit at 641, the frame is smaller than GStreamer expects, and the
recorder used to write blank or undecodable video while every counter said it was fine.

FrameLayout knows both sizes. It tells GStreamer about unpadded rows with a GstVideoMeta (no copy), removes
padding for code that indexes the plane itself, and recognises a frame that is too short to be whole.
A GstVideoMeta only helps inside this process: GStreamer 1.28.10 discards it on the receiving end of
unixfd, and shmsink sends bytes only.
"""
from __future__ import annotations

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo

from .formats import packed_planes


class FrameLayout:
    def __init__(self, fmt: str, width: int, height: int):
        self.format, self.width, self.height = fmt, int(width), int(height)
        caps = Gst.Caps.from_string(f"video/x-raw,format={fmt},width={self.width},height={self.height}")
        info = GstVideo.VideoInfo.new_from_caps(caps)
        n = info.finfo.n_planes
        self.size = info.size                    # with GStreamer's padding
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
