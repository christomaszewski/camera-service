// CamHeaderBridge (JP6 / GStreamer 1.20): consume the core's `application/x-cam-frame` shm endpoint
// and republish each frame as sensor_msgs/Image, with header.stamp from the per-frame hardware (PTP)
// timestamp carried in the 36-byte header. This is the legacy transport: shm drops caps/PTS/meta, so
// the core prepends a header. (JP7 uses the header-free unixfd transport -- see cam_unixfd_bridge.cpp.)
//
// Color on JP6: this component always publishes the mosaic labeled bayer_* (option A). When debayer is
// requested the launch file composes image_proc::DebayerNode into the same container (intra-process,
// zero-copy) -- so there is no in-process demosaic here anymore.
//
// The FrameHeader below MUST match cam_driver/transport.py (struct "<4sHHQQHHIBBH", 36 bytes, LE).
// Jetson (arm64) and x86 are both little-endian, so a packed struct maps the wire bytes directly.
#include <cstring>

#include <rclcpp_components/register_node_macro.hpp>

#include "cam_bridge_base.hpp"

namespace cam_ros2_bridge {
namespace {

constexpr char kMagic[4] = {'C', 'A', 'M', 'F'};
constexpr uint16_t kVersion = 1;

#pragma pack(push, 1)
struct FrameHeader {
  char     magic[4];     // "CAMF"
  uint16_t version;
  uint16_t header_len;   // offset to pixel data
  uint64_t timestamp_ns; // absolute capture time (ns); PTP epoch when locked
  uint64_t frame_id;
  uint16_t width;
  uint16_t height;
  uint32_t pixfmt;       // 1=GRAY8 2=GRAY16_LE 3=GRAY16_BE 4=I420 5=NV12 6=YUY2 7=RGB 8=BGR
                         // 9=NV24 10=YV12 11=UYVY 12=RGBA 13=BGRA 14=RGBx 15=BGRx
  uint8_t  ts_source;    // 0=ptp_chunk 1=camera 2=system 3=sof 4=rtp_ntp
  uint8_t  flags;
  uint16_t colorimetry;  // how YUV becomes RGB (frame_image.hpp); 0 = not stated, as from older cores
};
#pragma pack(pop)
static_assert(sizeof(FrameHeader) == 36, "FrameHeader must match transport.py (36 bytes)");

struct PixInfo {
  GstVideoFormat format;
  const char* encoding;   // sensor_msgs encoding published (rgb8 for YUV, which is converted)
};

bool pixfmt_info(uint32_t code, PixInfo& out) {
  switch (code) {   // mirrors cam_driver/transport.py _CODE_TO_GST
    case 1: out = {GST_VIDEO_FORMAT_GRAY8, "mono8"}; return true;
    case 2: out = {GST_VIDEO_FORMAT_GRAY16_LE, "mono16"}; return true;
    case 3: out = {GST_VIDEO_FORMAT_GRAY16_BE, "mono16"}; return true;
    case 4: out = {GST_VIDEO_FORMAT_I420, "rgb8"}; return true;   // every decoded (USB MJPEG, RTSP) camera
    case 5: out = {GST_VIDEO_FORMAT_NV12, "rgb8"}; return true;
    case 6: out = {GST_VIDEO_FORMAT_YUY2, "rgb8"}; return true;
    case 7: out = {GST_VIDEO_FORMAT_RGB, "rgb8"}; return true;
    case 8: out = {GST_VIDEO_FORMAT_BGR, "bgr8"}; return true;
    case 9: out = {GST_VIDEO_FORMAT_NV24, "rgb8"}; return true;
    case 10: out = {GST_VIDEO_FORMAT_YV12, "rgb8"}; return true;
    case 11: out = {GST_VIDEO_FORMAT_UYVY, "rgb8"}; return true;
    case 12: out = {GST_VIDEO_FORMAT_RGBA, "rgba8"}; return true;
    case 13: out = {GST_VIDEO_FORMAT_BGRA, "bgra8"}; return true;
    // The 4th byte of an x-format is undefined and is published as alpha.
    case 14: out = {GST_VIDEO_FORMAT_RGBx, "rgba8"}; return true;
    case 15: out = {GST_VIDEO_FORMAT_BGRx, "bgra8"}; return true;
    default: return false;
  }
}

}  // namespace

class CamHeaderBridge : public CamBridgeBase {
 public:
  explicit CamHeaderBridge(const rclcpp::NodeOptions& options)
      : CamBridgeBase("cam_ros2_bridge", options, /*default_socket=*/"/tmp/cam/frames") {
    start_pipeline();
  }

  // MUST be the first thing this destructor does: stop the dataflow while `this` is still a
  // CamHeaderBridge. Once the base destructor runs, extract() is pure virtual again and a sample
  // still in flight aborts the process. See CamBridgeBase::stop_pipeline.
  ~CamHeaderBridge() override { stop_pipeline(); }

 protected:
  std::string pipeline_desc() const override {
    return "shmsrc socket-path=" + socket_path_ + " is-live=true ! "
           "application/x-cam-frame ! "
           "appsink name=sink emit-signals=true max-buffers=4 drop=true sync=false";
  }

  bool extract(GstSample*, GstBuffer*, const GstMapInfo& map, FrameMeta& out) override {
    if (map.size < sizeof(FrameHeader)) {
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000, "short buffer (%zu)", map.size);
      return false;
    }
    FrameHeader hdr;
    std::memcpy(&hdr, map.data, sizeof(hdr));
    if (std::memcmp(hdr.magic, kMagic, 4) != 0 || hdr.version != kVersion) {
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000, "bad header (magic/version)");
      return false;
    }
    // header_len is wire data: bound it before it becomes a pointer offset (an oversized value
    // would underflow src_size below and read past the mapped shm region).
    if (hdr.header_len < sizeof(FrameHeader) || hdr.header_len > map.size) {
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000,
                           "bad header_len %u (buffer %zu)", hdr.header_len, map.size);
      return false;
    }
    PixInfo pix;
    if (!pixfmt_info(hdr.pixfmt, pix)) {
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000, "unknown pixfmt %u", hdr.pixfmt);
      return false;
    }
    const uint8_t* src = map.data + hdr.header_len;   // header_len = forward-compatible pixel offset
    const size_t src_size = map.size - hdr.header_len;
    out.width = hdr.width;
    out.height = hdr.height;
    out.data = src;
    out.size = src_size;
    out.format = pix.format;
    out.colorimetry = cam_frame::colorimetry_from_header(hdr.colorimetry);
    // A bayer camera is labeled by the CAM_ROS_ENCODING hint (the header only knows GRAY8); mono/color
    // fall back to the header's pixfmt. image_proc (composed by the launch) does any debayering.
    out.encoding = (!encoding_.empty() && pix.format == GST_VIDEO_FORMAT_GRAY8) ? encoding_ : pix.encoding;
    out.big_endian = pix.format == GST_VIDEO_FORMAT_GRAY16_BE;
    out.stamp_ns = static_cast<int64_t>(hdr.timestamp_ns);
    out.frame_id = hdr.frame_id;
    return true;
  }
};

}  // namespace cam_ros2_bridge

RCLCPP_COMPONENTS_REGISTER_NODE(cam_ros2_bridge::CamHeaderBridge)
