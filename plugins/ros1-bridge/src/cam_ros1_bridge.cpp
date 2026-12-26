// cam_ros1_bridge: ROS 1 (Noetic) mirror of the ros2-bridge's CamHeaderBridge. Consumes the core's
// `application/x-cam-frame` shm endpoint -- the JP6 / GStreamer-<1.24 transport, since ROS 1 ships
// GStreamer 1.16 which has no unixfd -- and republishes each frame as sensor_msgs/Image, with
// header.stamp from the per-frame hardware (PTP) timestamp carried in the 36-byte header.
//
// Color: publishes the mosaic labeled bayer_* (option A); for color, run a ROS 1 image_proc/debayer
// nodelet (the launch file does this when params/debayer is set). A mono camera publishes mono8/16.
//
// The FrameHeader below MUST match cam_driver/transport.py (struct "<4sHHQQHHIBBH", 36 bytes, LE) --
// identical to the ros2 bridge's. arm64 + x86 are little-endian, so the packed struct maps wire bytes.
#include <unistd.h>

#include <atomic>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <gst/gst.h>
#include <gst/app/gstappsink.h>

#include <image_transport/image_transport.h>
#include <ros/ros.h>
#include <sensor_msgs/Image.h>

#include "frame_image.hpp"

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

const char* env_or(const char* key, const char* def) {
  const char* v = std::getenv(key);
  return (v && *v) ? v : def;
}

}  // namespace

class CamRos1Bridge {
 public:
  CamRos1Bridge(ros::NodeHandle& nh, ros::NodeHandle& pnh) {
    pnh.param<std::string>("socket_path", socket_path_, "/tmp/cam/frames");
    pnh.param<std::string>("topic", topic_, "image_raw");
    pnh.param<std::string>("frame_id", frame_id_, "camera");
    pnh.param<std::string>("encoding", encoding_, env_or("CAM_ROS_ENCODING", ""));  // bayer_*; "" = mono
    it_.reset(new image_transport::ImageTransport(nh));
    // image_transport gives the raw topic + a lazy <topic>/compressed (JPEG/PNG via
    // compressed_image_transport) that only costs CPU when something subscribes.
    pub_ = it_->advertise(topic_, 1);
    start_pipeline();
  }

  ~CamRos1Bridge() {
    // Flag first: the NULL transition below can race a producer going away in the same
    // `compose down`, and shmsrc legitimately posts ERROR/EOS then -- with the flag still false the
    // watcher reads that as a producer restart and `_exit(EXIT_FAILURE)`s, turning a clean stop into
    // an intermittent `Exited (1)`.
    stopping_ = true;
    // Then stop the dataflow, before the members go. on_sample() -> publish() reads frame_id_,
    // encoding_ and pub_, which are destroyed the instant this body returns, so a sample still in
    // flight on the GStreamer streaming thread is a use-after-free. Disconnect, then NULL (which
    // joins the streaming threads, so any in-flight callback has returned by the time it comes
    // back), then the bus join last -- previously that join ran FIRST and widened the window it was
    // standing in. Mirrors CamBridgeBase::stop_pipeline in the ros2 bridge.
    if (sink_ && sample_handler_) {
      g_signal_handler_disconnect(sink_, sample_handler_);
      sample_handler_ = 0;
    }
    if (pipeline_) gst_element_set_state(pipeline_, GST_STATE_NULL);
    if (bus_thread_.joinable()) bus_thread_.join();
    if (sink_) gst_object_unref(sink_);
    if (bus_) gst_object_unref(bus_);
    if (pipeline_) gst_object_unref(pipeline_);
  }

 private:
  void start_pipeline() {
    const std::string desc =
        "shmsrc socket-path=" + socket_path_ + " is-live=true ! "
        "application/x-cam-frame ! "
        "appsink name=sink emit-signals=true max-buffers=4 drop=true sync=false";
    GError* err = nullptr;
    pipeline_ = gst_parse_launch(desc.c_str(), &err);
    if (!pipeline_) {
      const std::string m = err ? err->message : "unknown";
      if (err) g_error_free(err);
      throw std::runtime_error("failed to build pipeline: " + m);
    }
    // Keep the appsink ref (released in the destructor): teardown needs the element and the handler
    // id to sever the callback before the members publish() reads are destroyed.
    sink_ = gst_bin_get_by_name(GST_BIN(pipeline_), "sink");
    if (!sink_) throw std::runtime_error("pipeline has no `appsink name=sink`");
    sample_handler_ = g_signal_connect(sink_, "new-sample",
                                       G_CALLBACK(&CamRos1Bridge::on_sample_static), this);
    if (gst_element_set_state(pipeline_, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE) {
      throw std::runtime_error("pipeline failed to reach PLAYING (is the core up and serving " +
                               socket_path_ + "?)");
    }
    // Watch the bus: shmsrc posts ERROR when the producer restarts and EOS when it stops. Without
    // this the node stays alive but silently delivers nothing -- invisible to the compose restart
    // policy. Recovery IS the container restart (the entrypoint re-waits for the socket), so exit
    // the process; _exit because destructors can block on the same wedged graph. (Mirrors the
    // ros2-bridge's CamBridgeBase.)
    bus_ = gst_element_get_bus(pipeline_);
    bus_thread_ = std::thread([this] {
      // Finite-timeout poll, NOT an infinite timed_pop: gst_bus_set_flushing() does not wake a
      // blocked popper (it only sets a flag and drains the queue), so an infinite wait would
      // deadlock the destructor's join() on every CLEAN shutdown (no ERROR/EOS ever arrives).
      while (!stopping_) {
        GstMessage* msg = gst_bus_timed_pop_filtered(
            bus_, 500 * GST_MSECOND,
            static_cast<GstMessageType>(GST_MESSAGE_ERROR | GST_MESSAGE_EOS));
        if (!msg) continue;                            // timeout tick -> re-check stopping_
        if (stopping_) { gst_message_unref(msg); return; }
        if (GST_MESSAGE_TYPE(msg) == GST_MESSAGE_ERROR) {
          GError* e = nullptr;
          gchar* dbg = nullptr;
          gst_message_parse_error(msg, &e, &dbg);
          ROS_FATAL("GStreamer ERROR: %s (%s) -- exiting; the container restart reconnects",
                    e ? e->message : "?", dbg ? dbg : "");
          if (e) g_error_free(e);
          g_free(dbg);
        } else {
          ROS_FATAL("transport EOS (producer stopped) -- exiting; the container restart reconnects");
        }
        gst_message_unref(msg);
        ::_exit(EXIT_FAILURE);
      }
    });
    ROS_INFO("consuming %s -> publishing '%s' (frame_id=%s)",
             socket_path_.c_str(), topic_.c_str(), frame_id_.c_str());
  }

  static GstFlowReturn on_sample_static(GstAppSink* sink, gpointer self) {
    return static_cast<CamRos1Bridge*>(self)->on_sample(sink);
  }

  GstFlowReturn on_sample(GstAppSink* sink) {
    GstSample* sample = gst_app_sink_pull_sample(sink);
    if (!sample) return GST_FLOW_OK;
    GstBuffer* buf = gst_sample_get_buffer(sample);
    GstMapInfo map;
    if (buf && gst_buffer_map(buf, &map, GST_MAP_READ)) {
      publish(map.data, map.size);
      gst_buffer_unmap(buf, &map);
    }
    gst_sample_unref(sample);
    return GST_FLOW_OK;
  }

  void publish(const uint8_t* data, size_t size) {
    if (size < sizeof(FrameHeader)) {
      ROS_WARN_THROTTLE(1.0, "short buffer (%zu)", size);
      return;
    }
    FrameHeader hdr;
    std::memcpy(&hdr, data, sizeof(hdr));
    if (std::memcmp(hdr.magic, kMagic, 4) != 0 || hdr.version != kVersion) {
      ROS_WARN_THROTTLE(1.0, "bad header (magic/version)");
      return;
    }
    // header_len is wire data: bound it before it becomes a pointer offset (an oversized value
    // would underflow `size - pixel_off` on the color path and read past the mapped shm region).
    if (hdr.header_len < sizeof(FrameHeader) || hdr.header_len > size) {
      ROS_WARN_THROTTLE(1.0, "bad header_len %u (buffer %zu)", hdr.header_len, size);
      return;
    }
    PixInfo pix;
    if (!pixfmt_info(hdr.pixfmt, pix)) {
      ROS_WARN_THROTTLE(1.0, "unknown pixfmt %u", hdr.pixfmt);
      return;
    }
    const size_t pixel_off = hdr.header_len;  // forward-compatible across header versions
    sensor_msgs::Image msg;
    msg.header.stamp.fromNSec(hdr.timestamp_ns);  // PTP capture time (epoch ns); fits ros::Time
    msg.header.frame_id = frame_id_;
    msg.height = hdr.height;
    msg.width = hdr.width;
    msg.is_bigendian = pix.format == GST_VIDEO_FORMAT_GRAY16_BE ? 1 : 0;
    GstVideoInfo info;
    if (!cam_frame::describe(pix.format, hdr.width, hdr.height,
                             cam_frame::colorimetry_from_header(hdr.colorimetry), size - pixel_off, info)) {
      ROS_WARN_THROTTLE(1.0, "not a whole frame: %zu bytes for %s %ux%u", size - pixel_off,
                        gst_video_format_to_string(pix.format), hdr.width, hdr.height);
      return;
    }
    // A bayer camera is labeled by the CAM_ROS_ENCODING hint (the header only knows GRAY8); mono/color
    // fall back to the header's pixfmt. A ROS 1 image_proc/debayer (run by the launch) does debayering.
    msg.encoding = (!encoding_.empty() && pix.format == GST_VIDEO_FORMAT_GRAY8) ? encoding_ : pix.encoding;
    if (!writer_.write(info, data + pixel_off, msg.data)) {
      ROS_WARN_THROTTLE(1.0, "GStreamer cannot convert %s to RGB", gst_video_format_to_string(pix.format));
      return;
    }
    msg.step = static_cast<uint32_t>(msg.data.size() / hdr.height);
    pub_.publish(msg);  // raw on <topic>; compressed_image_transport adds <topic>/compressed on demand
  }

  std::string socket_path_, topic_, frame_id_, encoding_;
  GstElement* pipeline_ = nullptr;
  GstElement* sink_ = nullptr;         // owned ref on the appsink; held so teardown can disconnect
  gulong sample_handler_ = 0;          // the new-sample connection, severed before teardown
  GstBus* bus_ = nullptr;              // watched for ERROR/EOS (producer restart) by bus_thread_
  std::thread bus_thread_;
  std::atomic<bool> stopping_{false};  // set by the destructor so the bus watcher exits quietly
  std::unique_ptr<image_transport::ImageTransport> it_;
  image_transport::Publisher pub_;
  cam_frame::ImageWriter writer_;      // used on the appsink's streaming thread only
};

int main(int argc, char** argv) {
  gst_init(&argc, &argv);
  ros::init(argc, argv, "cam_ros1_bridge");
  ros::NodeHandle nh, pnh("~");
  int rc = 0;
  try {
    CamRos1Bridge bridge(nh, pnh);  // GStreamer streaming thread publishes; ROS spinner keeps us alive
    ros::spin();
  } catch (const std::exception& e) {
    ROS_FATAL("%s", e.what());
    rc = 1;                         // startup failure must exit non-zero so the restart policy retries
  }
  gst_deinit();
  return rc;
}
