// CamUnixfdBridge (JP7 / GStreamer >= 1.24): consume the core's header-free `unixfdsink` endpoint and
// republish each frame as sensor_msgs/Image. unixfd carries native caps + buffer fields over SCM_RIGHTS,
// so there is no 36-byte header: the pixel format comes from the negotiated caps, the frame_id from
// buffer.offset, and the absolute (PTP) capture time from buffer.offset_end (the core puts it there
// because an absolute-ns PTS stalls downstream flow).
//
// Color on JP7: debayer happens IN THE GSTREAMER PIPELINE (`bayer2rgb`), not via a composed image_proc
// node -- so when params.debayer is set on a CFA camera this component publishes rgb8 directly.
#include <string>

#include <rclcpp_components/register_node_macro.hpp>

#include "cam_bridge_base.hpp"

namespace cam_ros2_bridge {
namespace {

// Read the negotiated GStreamer caps: geometry, pixel format, colorimetry, and the encoding to publish.
// Returns false on an unrecognized format.
//
// This table MUST cover every raw format the core can put on the unixfd caps -- i.e. everything in
// cam_driver/formats.py `_GST_RAW`, which is the same set cam_header_bridge.cpp's pixfmt_info carries
// as wire codes 1-15. It previously stopped at the 8 formats that existed when it was written, so on
// JP7 a UYVY/YV12/NV24/RGBA/BGRA/RGBx/BGRx source had EVERY frame dropped here behind a 1 Hz warning
// -- no ERROR, so the bus watcher never exited and the restart policy never fired -- while the identical
// config worked on JP6 through the header transport. tests/test_transport.py asserts the two tables
// stay in step.
bool caps_to_meta(GstCaps* caps, FrameMeta& out) {
  if (!caps || gst_caps_get_size(caps) == 0) return false;
  GstStructure* s = gst_caps_get_structure(caps, 0);
  const char* name = gst_structure_get_name(s);
  const char* fmt = gst_structure_get_string(s, "format");
  if (!name || !fmt) return false;
  if (!gst_structure_get_int(s, "width", &out.width) || !gst_structure_get_int(s, "height", &out.height) ||
      out.width <= 0 || out.height <= 0) {
    return false;
  }
  std::string& enc = out.encoding;
  const std::string n = name, f = fmt;
  if (n == "video/x-bayer") {
    out.format = GST_VIDEO_FORMAT_GRAY8;       // a mosaic is laid out like 8-bit grey
    if (f == "rggb") enc = "bayer_rggb8";
    else if (f == "grbg") enc = "bayer_grbg8";
    else if (f == "gbrg") enc = "bayer_gbrg8";
    else if (f == "bggr") enc = "bayer_bggr8";
    else return false;
    return true;
  }
  if (n == "video/x-raw") {
    out.format = gst_video_format_from_string(fmt);
    out.colorimetry = cam_frame::colorimetry_from_caps(gst_structure_get_string(s, "colorimetry"));
    out.big_endian = f == "GRAY16_BE";
    if (f == "GRAY8") enc = "mono8";
    else if (f == "GRAY16_LE" || f == "GRAY16_BE") enc = "mono16";
    else if (f == "RGB") enc = "rgb8";
    else if (f == "BGR") enc = "bgr8";
    // YUV: publish() converts it to RGB
    else if (f == "I420" || f == "NV12" || f == "YUY2" || f == "YV12" || f == "UYVY" || f == "NV24") enc = "rgb8";
    // The 4th byte of an x-format is undefined and is published as alpha.
    else if (f == "RGBA" || f == "RGBx") enc = "rgba8";
    else if (f == "BGRA" || f == "BGRx") enc = "bgra8";
    else return false;
    return true;
  }
  return false;
}

}  // namespace

class CamUnixfdBridge : public CamBridgeBase {
 public:
  explicit CamUnixfdBridge(const rclcpp::NodeOptions& options)
      : CamBridgeBase("cam_ros2_bridge", options, /*default_socket=*/"/tmp/cam/unixfd") {
    start_pipeline();
  }

  // MUST be the first thing this destructor does: stop the dataflow while `this` is still a
  // CamUnixfdBridge. Once the base destructor runs, extract() is pure virtual again and a sample
  // still in flight aborts the process. See CamBridgeBase::stop_pipeline.
  ~CamUnixfdBridge() override { stop_pipeline(); }

 protected:
  std::string pipeline_desc() const override {
    // Debayer in-pipeline only for a CFA camera (the CAM_ROS_ENCODING hint is bayer_* there). bayer2rgb
    // reads the pattern from the input caps; videoconvert normalizes its RGBx output to a clean RGB
    // plane. Mono (or debayer off) is a straight passthrough -- the appsink reads the format off caps.
    std::string chain = "unixfdsrc socket-path=" + socket_path_ + " ! ";
    if (debayer_ && encoding_.rfind("bayer_", 0) == 0) {
      chain += "bayer2rgb ! videoconvert ! video/x-raw,format=RGB ! ";
    }
    chain += "appsink name=sink emit-signals=true max-buffers=4 drop=true sync=false";
    return chain;
  }

  bool extract(GstSample* sample, GstBuffer* buf, const GstMapInfo& map, FrameMeta& out) override {
    if (!caps_to_meta(gst_sample_get_caps(sample), out)) {
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000, "unrecognized caps on unixfd sample");
      return false;
    }
    out.data = map.data;     // unixfd carries the bare plane (no header) -> offset 0
    out.size = map.size;
    // Native buffer fields the core set (and that survive the optional bayer2rgb/videoconvert transform):
    // frame_id in OFFSET, absolute capture ns in OFFSET_END. Guard against NONE after a transform.
    const guint64 off = GST_BUFFER_OFFSET(buf);
    const guint64 off_end = GST_BUFFER_OFFSET_END(buf);
    out.frame_id = (off == GST_BUFFER_OFFSET_NONE) ? 0 : off;
    out.stamp_ns = (off_end == GST_BUFFER_OFFSET_NONE) ? 0 : static_cast<int64_t>(off_end);
    return true;
  }
};

}  // namespace cam_ros2_bridge

RCLCPP_COMPONENTS_REGISTER_NODE(cam_ros2_bridge::CamUnixfdBridge)
