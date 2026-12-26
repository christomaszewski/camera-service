// A raw frame as the core's live transports carry it -> the pixels of a sensor_msgs Image: rows without
// padding, and RGB where the frame is YUV (sensor_msgs has no encoding for the planar YUV formats).
//
// THE SAME FILE in plugins/ros1-bridge/src and plugins/ros2-bridge/src: the two packages are built from
// their own directories. core-driver/tests/test_transport.py checks that the copies are identical.
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <vector>

#include <gst/video/video.h>

namespace cam_frame {

// The colorimetry field of the 36-byte header (transport.py pack_colorimetry). Range and matrix are what
// the conversion needs; 0 = the core does not know.
inline GstVideoColorimetry colorimetry_from_header(uint16_t field) {
  GstVideoColorimetry c{};
  c.range = static_cast<GstVideoColorRange>(field & 0x3);
  c.matrix = static_cast<GstVideoColorMatrix>((field >> 2) & 0x7);
  return c;
}

// ... and the same from the `colorimetry` field of video/x-raw caps (null when they have none).
inline GstVideoColorimetry colorimetry_from_caps(const char* text) {
  GstVideoColorimetry c{};
  if (!text || !gst_video_colorimetry_from_string(&c, text)) return GstVideoColorimetry{};
  return c;
}

// Where the rows of a `size`-byte frame are, and what its colours mean. False: not a whole frame.
//
// The core pads rows to a multiple of 4 bytes, as GStreamer does. Versions up to v1.14 sent a camera's
// frame without padding, which only the size tells apart. An unknown range or matrix keeps GStreamer's
// default for the picture height: limited range, BT.601 up to 576 rows and BT.709 above.
inline bool describe(GstVideoFormat format, int width, int height, const GstVideoColorimetry& colors,
                     size_t size, GstVideoInfo& info) {
  if (width <= 0 || height <= 0 || format == GST_VIDEO_FORMAT_UNKNOWN) return false;
  gst_video_info_set_format(&info, format, static_cast<guint>(width), static_cast<guint>(height));
  if (GST_VIDEO_INFO_IS_YUV(&info)) {
    if (colors.range != GST_VIDEO_COLOR_RANGE_UNKNOWN) info.colorimetry.range = colors.range;
    if (colors.matrix != GST_VIDEO_COLOR_MATRIX_UNKNOWN && colors.matrix != GST_VIDEO_COLOR_MATRIX_RGB)
      info.colorimetry.matrix = colors.matrix;
  }
  if (size >= info.size) return true;
  size_t at = 0;
  for (guint p = 0; p < GST_VIDEO_INFO_N_PLANES(&info); ++p) {
    // Component p lies in plane p, or (YV12) in the plane of the same size next to it.
    const gint row = GST_VIDEO_FORMAT_INFO_SCALE_WIDTH(info.finfo, p, width) *
                     GST_VIDEO_FORMAT_INFO_PSTRIDE(info.finfo, p);
    info.offset[p] = at;
    info.stride[p] = row;
    at += static_cast<size_t>(row) * GST_VIDEO_FORMAT_INFO_SCALE_HEIGHT(info.finfo, p, height);
  }
  info.size = at;
  return size == at;
}

// Writes frames into message storage. Keeps GStreamer's converter between frames of the same kind, so it
// belongs to one thread. The conversion goes straight into `out`: no RGB-sized copy on the way.
class ImageWriter {
 public:
  ImageWriter() = default;
  ImageWriter(const ImageWriter&) = delete;
  ImageWriter& operator=(const ImageWriter&) = delete;
  ~ImageWriter() {
    if (converter_) gst_video_converter_free(converter_);
  }

  // `out` becomes the picture, its rows back to back. `data` must hold info.size bytes.
  bool write(const GstVideoInfo& info, const uint8_t* data, std::vector<uint8_t>& out) {
    const size_t width = static_cast<size_t>(GST_VIDEO_INFO_WIDTH(&info));
    const size_t height = static_cast<size_t>(GST_VIDEO_INFO_HEIGHT(&info));
    if (!GST_VIDEO_INFO_IS_YUV(&info)) {
      const size_t row = width * GST_VIDEO_INFO_COMP_PSTRIDE(&info, 0);
      const size_t stride = static_cast<size_t>(GST_VIDEO_INFO_PLANE_STRIDE(&info, 0));
      if (stride == row) {
        out.assign(data, data + row * height);
        return true;
      }
      out.clear();
      out.reserve(row * height);
      for (size_t y = 0; y < height; ++y) out.insert(out.end(), data + y * stride, data + y * stride + row);
      return true;
    }
    if (!converter_ || !gst_video_info_is_equal(&info, &in_)) {
      if (converter_) gst_video_converter_free(converter_);
      in_ = info;
      gst_video_info_set_format(&rgb_, GST_VIDEO_FORMAT_RGB, static_cast<guint>(width), static_cast<guint>(height));
      rgb_.stride[0] = static_cast<gint>(width * 3);
      rgb_.size = width * 3 * height;
      // Each pixel takes the chroma sample that covers it. Interpolating between samples, the default for
      // most formats, costs up to half as much again and bleeds colour across edges.
      converter_ = gst_video_converter_new(&in_, &rgb_, gst_structure_new(
          "options", GST_VIDEO_CONVERTER_OPT_CHROMA_MODE, GST_TYPE_VIDEO_CHROMA_MODE,
          GST_VIDEO_CHROMA_MODE_NONE, nullptr));
    }
    if (!converter_) return false;
    out.resize(rgb_.size);
    GstVideoFrame from, to;      // plain descriptions of the two pictures: there is no GstBuffer to map
    std::memset(&from, 0, sizeof(from));
    std::memset(&to, 0, sizeof(to));
    from.info = in_;
    to.info = rgb_;
    for (guint p = 0; p < GST_VIDEO_INFO_N_PLANES(&in_); ++p)
      from.data[p] = const_cast<uint8_t*>(data) + GST_VIDEO_INFO_PLANE_OFFSET(&in_, p);
    to.data[0] = out.data();
    gst_video_converter_frame(converter_, &from, &to);
    return true;
  }

 private:
  GstVideoConverter* converter_ = nullptr;
  GstVideoInfo in_{};
  GstVideoInfo rgb_{};
};

}  // namespace cam_frame
