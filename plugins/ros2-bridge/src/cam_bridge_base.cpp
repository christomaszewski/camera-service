#include "cam_bridge_base.hpp"

#include <unistd.h>

#include <chrono>
#include <cstdlib>

namespace cam_ros2_bridge {

const char* env_or(const char* key, const char* def) {
  const char* v = std::getenv(key);
  return (v && *v) ? v : def;
}

CamBridgeBase::CamBridgeBase(const std::string& node_name, const rclcpp::NodeOptions& options,
                               const std::string& default_socket_path)
    : rclcpp::Node(node_name, options) {
  // As a composable component there is no main() to gst_init() for us (component_container_mt knows
  // nothing about GStreamer), so do it here. gst_init is idempotent -> safe with multiple components
  // sharing the container. Without it the element registry is empty and parse_launch finds nothing.
  gst_init(nullptr, nullptr);
  socket_path_ = declare_parameter<std::string>("socket_path", default_socket_path);
  topic_ = declare_parameter<std::string>("topic", "image_raw");
  frame_id_ = declare_parameter<std::string>("frame_id", "camera");
  encoding_ = declare_parameter<std::string>("encoding", env_or("CAM_ROS_ENCODING", ""));
  debayer_ = declare_parameter<bool>("debayer", std::string(env_or("CAM_DEBAYER", "false")) == "true");
  // Optional outbound throttle: cap the publish rate by dropping frames (the core keeps its native
  // frame_rate for recording/preview; only the ROS graph sees fewer frames). 0 = every frame.
  publish_rate_ = declare_parameter<double>("publish_rate", std::atof(env_or("CAM_ROS_PUBLISH_RATE", "0")));
  if (publish_rate_ > 0.0) min_period_ns_ = static_cast<int64_t>(1e9 / publish_rate_);
  // Idle gate: with no subscriber on the topic (raw or compressed) frames are dropped as they leave
  // the transport source, before the debayer / convert / message copy. Measured on an R39 Orin, 5 MP
  // Bayer at 24 fps, nobody subscribed: 64% of a core with debayer on, 11% with it off. The first frame
  // after a subscriber matches goes through. CAM_ROS_IDLE_GATE=false publishes regardless, as before.
  idle_gate_ = declare_parameter<bool>("idle_gate", std::string(env_or("CAM_ROS_IDLE_GATE", "true")) != "false");

  // image_transport gives the raw topic + a lazy `<topic>/compressed` (JPEG/PNG via
  // compressed_image_transport) that only costs CPU when something subscribes.
  pub_ = image_transport::create_publisher(this, topic_, rclcpp::SensorDataQoS().get_rmw_qos_profile());
}

void CamBridgeBase::stop_pipeline() {
  if (stopped_) return;
  stopped_ = true;
  // Raise the flag FIRST. It is free, and it makes the bus watcher ignore everything that follows:
  // the NULL transition below tears the graph down while the producer may be going away in the same
  // `compose down`, so shmsrc/unixfdsrc legitimately posts ERROR/EOS mid-teardown. With the flag
  // still false the watcher treats that as a producer restart and `_exit(EXIT_FAILURE)`s -- a CLEAN
  // stop reported as `Exited (1)`, intermittently, which is a ghost to debug.
  stopping_ = true;
  // Then order the rest by what it protects. Disconnect, so no NEW sample can enter on_new_sample().
  // Then NULL, which joins the streaming threads -- so by the time set_state returns, any IN-FLIGHT
  // callback has also returned and no further virtual dispatch through this object is possible. The
  // bus JOIN goes last because it is the slow part (up to one 500 ms poll tick); only the join has
  // to be last, which is why the flag is hoisted above it.
  if (sink_ && sample_handler_) {
    g_signal_handler_disconnect(sink_, sample_handler_);
    sample_handler_ = 0;
  }
  if (pipeline_) gst_element_set_state(pipeline_, GST_STATE_NULL);
  if (bus_thread_.joinable()) bus_thread_.join();
}

CamBridgeBase::~CamBridgeBase() {
  // Subclass destructors call stop_pipeline() first (see the header); this is only the no-op tail
  // for that, plus the ref cleanup. It CANNOT substitute for the subclass call -- reaching here
  // with the dataflow still live means the derived subobject is already gone.
  stop_pipeline();
  if (sink_) gst_object_unref(sink_);
  if (bus_) gst_object_unref(bus_);
  if (pipeline_) gst_object_unref(pipeline_);
}

namespace {
std::string error_text(GstMessage* msg) {
  GError* e = nullptr;
  gchar* dbg = nullptr;
  gst_message_parse_error(msg, &e, &dbg);
  const std::string text = std::string(e ? e->message : "?") + " (" + (dbg ? dbg : "") + ")";
  if (e) g_error_free(e);
  g_free(dbg);
  return text;
}
}  // namespace

// Used for a failed start too, instead of an exception: the component container catches what a constructor
// throws, logs it and lives on with no node in it, "Up" and silent for good.
void CamBridgeBase::give_up(const std::string& why) {
  RCLCPP_FATAL(get_logger(), "%s -- exiting; the container restart reconnects", why.c_str());
  ::_exit(EXIT_FAILURE);
}

void CamBridgeBase::start_pipeline() {
  const std::string desc = pipeline_desc();
  RCLCPP_INFO(get_logger(), "pipeline: %s", desc.c_str());
  GError* err = nullptr;
  pipeline_ = gst_parse_launch(desc.c_str(), &err);
  if (!pipeline_) {
    give_up(std::string("failed to build the pipeline: ") + (err ? err->message : "unknown"));
  }
  // Keep the appsink ref (released in the destructor): stop_pipeline() needs the element and the
  // handler id to sever the callback before this object starts coming apart.
  sink_ = gst_bin_get_by_name(GST_BIN(pipeline_), "sink");
  if (!sink_) give_up("the pipeline has no `appsink name=sink`");
  sample_handler_ = g_signal_connect(sink_, "new-sample",
                                     G_CALLBACK(&CamBridgeBase::on_new_sample_static), this);
  // Frames nobody will receive are dropped where they ENTER the pipeline -- the idle gate and the
  // publish_rate throttle both sit on the transport source's pad, ahead of any bayer2rgb/videoconvert.
  // (The throttle used to sit at the appsink: a 5 MP Bayer camera capped to 5 Hz still debayered all
  // of its frames.) Events pass, so caps are negotiated while idle and the first wanted frame flows.
  GstIterator* sources = gst_bin_iterate_sources(GST_BIN(pipeline_));
  GValue item = G_VALUE_INIT;
  while (gst_iterator_next(sources, &item) == GST_ITERATOR_OK) {
    GstElement* src = GST_ELEMENT(g_value_get_object(&item));
    if (GstPad* pad = gst_element_get_static_pad(src, "src")) {
      gst_pad_add_probe(pad, GST_PAD_PROBE_TYPE_BUFFER, &CamBridgeBase::on_source_buffer_static, this, nullptr);
      gst_object_unref(pad);
    }
    g_value_reset(&item);
  }
  g_value_unset(&item);
  gst_iterator_free(sources);
  bus_ = gst_element_get_bus(pipeline_);
  if (gst_element_set_state(pipeline_, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE) {
    GstMessage* msg = gst_bus_pop_filtered(bus_, GST_MESSAGE_ERROR);
    give_up("cannot read " + socket_path_ + " (is the core up?): " + (msg ? error_text(msg) : "no reason given"));
  }
  // Watch the bus: shmsrc/unixfdsrc post ERROR when the producer restarts (the core re-binds its
  // socket) and EOS when it stops. Without this the node stays alive but silently delivers nothing
  // -- invisible to the compose restart policy and any healthcheck. Recovery IS the container
  // restart (the entrypoint re-waits for the socket), so exit the process rather than trying to
  // rebuild a wedged GStreamer graph in place. _exit: no clean teardown wanted -- destructors can
  // block on that same wedged graph, and the OS reclaims everything on restart anyway.
  bus_thread_ = std::thread([this] {
    // Finite-timeout poll, NOT an infinite timed_pop: gst_bus_set_flushing() does not wake a
    // blocked popper (it only sets a flag and drains the queue), so an infinite wait would
    // deadlock the destructor's join() on every CLEAN shutdown (no ERROR/EOS ever arrives).
    while (!stopping_) {
      GstMessage* msg = gst_bus_timed_pop_filtered(
          bus_, 500 * GST_MSECOND,
          static_cast<GstMessageType>(GST_MESSAGE_ERROR | GST_MESSAGE_EOS));
      if (!msg) continue;                              // timeout tick -> re-check stopping_
      if (stopping_) { gst_message_unref(msg); return; }
      give_up(GST_MESSAGE_TYPE(msg) == GST_MESSAGE_ERROR ? "GStreamer ERROR: " + error_text(msg)
                                                         : "transport EOS (producer stopped)");
    }
  });
  RCLCPP_INFO(get_logger(), "consuming %s -> publishing '%s' (frame_id=%s, debayer=%s, publish_rate=%.3g%s, %s)",
              socket_path_.c_str(), topic_.c_str(), frame_id_.c_str(), debayer_ ? "true" : "false",
              publish_rate_, min_period_ns_ ? " Hz" : " [unthrottled]",
              idle_gate_ ? "idle while unsubscribed" : "publishing with or without subscribers");
}

GstPadProbeReturn CamBridgeBase::on_source_buffer_static(GstPad*, GstPadProbeInfo*, gpointer self) {
  auto* bridge = static_cast<CamBridgeBase*>(self);
  if (bridge->idle_gate_ && bridge->pub_.getNumSubscribers() == 0) return GST_PAD_PROBE_DROP;
  return bridge->throttle_drop() ? GST_PAD_PROBE_DROP : GST_PAD_PROBE_OK;
}

GstFlowReturn CamBridgeBase::on_new_sample_static(GstAppSink* sink, gpointer self) {
  return static_cast<CamBridgeBase*>(self)->on_new_sample(sink);
}

GstFlowReturn CamBridgeBase::on_new_sample(GstAppSink* sink) {
  GstSample* sample = gst_app_sink_pull_sample(sink);
  if (!sample) return GST_FLOW_OK;
  GstBuffer* buf = gst_sample_get_buffer(sample);
  GstMapInfo map;
  if (buf && gst_buffer_map(buf, &map, GST_MAP_READ)) {
    FrameMeta meta;
    if (extract(sample, buf, map, meta)) {
      publish(meta);
    }
    gst_buffer_unmap(buf, &map);
  }
  gst_sample_unref(sample);
  return GST_FLOW_OK;
}

bool CamBridgeBase::throttle_drop() {
  if (min_period_ns_ == 0) return false;
  // Single caller thread (the transport source's streaming thread) -> plain int64 state, no lock.
  const int64_t now = std::chrono::duration_cast<std::chrono::nanoseconds>(
      std::chrono::steady_clock::now().time_since_epoch()).count();
  if (now < next_pub_ns_) return true;
  // Steady state advances the deadline by the period (not `now + period`): with a quantized source
  // (e.g. 25 fps capped to 10 Hz) the publishes alternate around the deadline and the AVERAGE rate
  // holds publish_rate, instead of locking onto the next slower frame multiple. A full period past
  // the deadline (first frame, source slower than the cap, producer stall) re-anchors at
  // `now + period` -- so a stall never yields a back-to-back publish when frames resume.
  next_pub_ns_ = (now - next_pub_ns_ >= min_period_ns_) ? now + min_period_ns_
                                                        : next_pub_ns_ + min_period_ns_;
  return false;
}

void CamBridgeBase::publish(const FrameMeta& m) {
  GstVideoInfo info;
  if (!m.data || !cam_frame::describe(m.format, m.width, m.height, m.colorimetry, m.size, info)) {
    RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000, "not a whole frame: %zu bytes for %s %dx%d",
                         m.size, gst_video_format_to_string(m.format), m.width, m.height);
    return;
  }
  // Publish a ConstSharedPtr: with intra-process comms enabled (set by the container when this
  // component is loaded), a same-process subscriber -- e.g. image_proc::DebayerNode on JP6 -- receives
  // the shared buffer by pointer, no copy/serialization. The message owns its pixels because the
  // GstBuffer is recycled: copied once, or converted straight into that storage.
  auto msg = std::make_shared<sensor_msgs::msg::Image>();
  msg->header.stamp = rclcpp::Time(m.stamp_ns);   // PTP capture time when locked
  msg->header.frame_id = frame_id_;
  msg->height = static_cast<uint32_t>(m.height);
  msg->width = static_cast<uint32_t>(m.width);
  msg->encoding = m.encoding;
  msg->is_bigendian = m.big_endian ? 1 : 0;
  if (!writer_.write(info, m.data, msg->data)) {
    RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000, "GStreamer cannot convert %s to RGB",
                         gst_video_format_to_string(m.format));
    return;
  }
  msg->step = static_cast<uint32_t>(msg->data.size() / m.height);
  pub_.publish(msg);   // raw on <topic>; compressed_image_transport adds <topic>/compressed on demand
}

}  // namespace cam_ros2_bridge
