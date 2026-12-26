// Exercise the actual component library: both wire formats -> the pixels of a ROS message, for every pixel
// format, with and without row padding, and for each way a camera maps YUV to RGB. And a bridge that finds
// no core to connect to.
#include "cam_bridge_base.hpp"

#include <class_loader/class_loader.hpp>
#include <rclcpp_components/node_factory.hpp>
#include <gst/app/gstappsrc.h>
#include <gst/allocators/gstfdmemory.h>

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

using Bytes = std::vector<uint8_t>;
using namespace std::chrono_literals;

namespace {
void require(bool ok, const std::string& why) {
  if (!ok) throw std::runtime_error(why);
}

// 6 pixels is the smallest width where rows, chroma rows and RGB rows all need padding (as at 854).
constexpr int kW = 6, kH = 4;
using Rgb = std::array<uint8_t, 3>;
// One colour per 2x2 cell, so that subsampled chroma says exactly what full chroma does.
const std::array<Rgb, 6> kCells{{{255, 0, 0}, {0, 255, 0}, {0, 0, 255}, {200, 200, 40}, {20, 120, 180}, {128, 128, 128}}};
Rgb pixel(int x, int y) { return kCells[(y / 2) * (kW / 2) + x / 2]; }

struct Colors { const char* caps; uint16_t range, matrix, transfer, primaries; double kr, kb; bool full; };
// GStreamer's numbers; nullptr = not labelled, which at this height means limited-range BT.601.
const std::array<Colors, 5> kColors{{
  {nullptr, 0, 0, 0, 0, .299, .114, false},
  {"bt601", 2, 4, 16, 4, .299, .114, false},
  {"bt709", 2, 3, 5, 1, .2126, .0722, false},
  {"1:4:0:0", 1, 4, 0, 0, .299, .114, true},
  {"1:3:5:1", 1, 3, 5, 1, .2126, .0722, true}}};

Rgb to_yuv(const Rgb& c, const Colors& how) {
  const double r = c[0], g = c[1], b = c[2], y = how.kr * r + (1 - how.kr - how.kb) * g + how.kb * b;
  const double u = (b - y) / (2 * (1 - how.kb)), v = (r - y) / (2 * (1 - how.kr));
  auto byte = [](double value) { return static_cast<uint8_t>(std::lround(std::min(255., std::max(0., value)))); };
  if (how.full) return {byte(y), byte(128 + u), byte(128 + v)};
  return {byte(16 + y * 219 / 255), byte(128 + u * 224 / 255), byte(128 + v * 224 / 255)};
}

struct Format { const char* name; uint32_t code; bool yuv; };
const std::array<Format, 6> kYuv{{{"I420", 4, true}, {"NV12", 5, true}, {"YUY2", 6, true},
                                  {"NV24", 9, true}, {"YV12", 10, true}, {"UYVY", 11, true}}};

// The test picture in `format`, its rows padded to 4 bytes or not.
Bytes picture(const std::string& format, const Colors& how, bool padded) {
  Bytes out;
  auto end_row = [&](size_t start) { while (padded && (out.size() - start) % 4) out.push_back(0xEE); };
  auto at = [&](int x, int y) { return to_yuv(pixel(x, y), how); };
  if (format == "RGB") {
    for (int y = 0; y < kH; ++y) {
      const size_t start = out.size();
      for (int x = 0; x < kW; ++x) for (uint8_t v : pixel(x, y)) out.push_back(v);
      end_row(start);
    }
    return out;
  }
  const bool packed = format == "YUY2" || format == "UYVY";
  for (int y = 0; y < kH; ++y) {
    const size_t start = out.size();
    for (int x = 0; x < kW; ++x) {
      const Rgb c = at(x, y);
      const uint8_t chroma = c[1 + x % 2];
      if (format == "UYVY") out.push_back(chroma);
      out.push_back(c[0]);
      if (format == "YUY2") out.push_back(chroma);
    }
    end_row(start);
  }
  if (packed || format == "GRAY8" || format == "rggb") return out;
  if (format == "NV12" || format == "NV24") {
    const int sub = format == "NV12" ? 2 : 1;
    for (int y = 0; y < kH; y += sub) {
      const size_t start = out.size();
      for (int x = 0; x < kW; x += sub) { out.push_back(at(x, y)[1]); out.push_back(at(x, y)[2]); }
      end_row(start);
    }
    return out;
  }
  for (int plane : format == "YV12" ? std::array<int, 2>{2, 1} : std::array<int, 2>{1, 2}) {
    for (int y = 0; y < kH; y += 2) {
      const size_t start = out.size();
      for (int x = 0; x < kW; x += 2) out.push_back(at(x, y)[plane]);
      end_row(start);
    }
  }
  return out;
}

// Worst difference from the picture the camera saw. GStreamer's 8-bit conversion is good to about 7.
int color_error(const Bytes& rgb) {
  int worst = 0;
  for (int y = 0; y < kH; ++y) for (int x = 0; x < kW; ++x) for (int k = 0; k < 3; ++k)
    worst = std::max(worst, std::abs(int(rgb[(y * kW + x) * 3 + k]) - int(pixel(x, y)[k])));
  return worst;
}

void writer_checks() {
  for (const auto& format : kYuv) {
    const auto id = gst_video_format_from_string(format.name);
    GstVideoInfo info;
    require(picture(format.name, kColors[0], true).size() ==
            (gst_video_info_set_format(&info, id, kW, kH), info.size), std::string(format.name) + ": test layout");
    for (bool padded : {true, false}) {
      const auto data = picture(format.name, kColors[2], padded);
      cam_frame::ImageWriter writer;
      Bytes out(kW * kH * 3, 99);
      const auto* storage = out.data();
      require(cam_frame::describe(id, kW, kH, cam_frame::colorimetry_from_caps("bt709"), data.size(), info) &&
              writer.write(info, data.data(), out), format.name);
      require(out.data() == storage, "the writer must convert into the message's own storage");
      require(color_error(out) <= 8, std::string(format.name) + " colours are wrong");
      for (size_t n = 0; n < data.size(); ++n) {
        if (n == picture(format.name, kColors[2], false).size()) continue;    // the unpadded frame is whole
        require(!cam_frame::describe(id, kW, kH, {}, n, info), std::string(format.name) + " accepted a short frame");
      }
    }
  }
}

void append_le(Bytes& out, uint64_t value, size_t n) {
  for (size_t i = 0; i < n; ++i) out.push_back(static_cast<uint8_t>(value >> (8 * i)));
}

Bytes header(const Bytes& data, uint32_t code, const Colors& how, uint64_t stamp) {
  Bytes out{'C', 'A', 'M', 'F'};
  append_le(out, 1, 2); append_le(out, 36, 2); append_le(out, stamp, 8);
  append_le(out, 17, 8); append_le(out, kW, 2); append_le(out, kH, 2);
  append_le(out, code, 4); append_le(out, 2, 1); append_le(out, 0, 1);
  append_le(out, how.range | how.matrix << 2 | how.transfer << 5 | how.primaries << 10, 2);
  out.insert(out.end(), data.begin(), data.end());
  return out;
}

struct Producer {
  GstElement* pipeline = nullptr;
  GstElement* source = nullptr;
  bool unixfd;
  std::string path;
  uint64_t seq = 0;

  explicit Producer(bool fd) : unixfd(fd) {
    path = "/tmp/cam-bridge-copy-" + std::to_string(getpid()) + (fd ? "-fd" : "-header");
    const std::string sink = fd ? "unixfdsink" : "shmsink wait-for-connection=false";
    const std::string desc = "appsrc name=source is-live=true format=time ! " + sink +
                             " socket-path=" + path + " sync=false";
    GError* error = nullptr;
    pipeline = gst_parse_launch(desc.c_str(), &error);
    const std::string detail = error ? error->message : "";
    if (error) g_error_free(error);
    require(pipeline && detail.empty(), "producer pipeline: " + detail);
    source = gst_bin_get_by_name(GST_BIN(pipeline), "source");
    require(gst_element_set_state(pipeline, GST_STATE_PLAYING) != GST_STATE_CHANGE_FAILURE,
            "producer did not start");
  }
  ~Producer() {
    if (pipeline) gst_element_set_state(pipeline, GST_STATE_NULL);
    if (source) gst_object_unref(source);
    if (pipeline) gst_object_unref(pipeline);
    unlink(path.c_str());
  }
  void push(const Bytes& pixels, const std::string& format, uint32_t code, const Colors& how, uint64_t stamp) {
    const auto data = unixfd ? pixels : header(pixels, code, how, stamp);
    const std::string caps_text = !unixfd ? "application/x-cam-frame" :
        (format == "rggb" ? "video/x-bayer,format=" : "video/x-raw,format=") + format + ",width=" +
        std::to_string(kW) + ",height=" + std::to_string(kH) + ",framerate=30/1" +
        (how.caps ? std::string(",colorimetry=(string)") + how.caps : "");
    GstCaps* caps = gst_caps_from_string(caps_text.c_str());
    gst_app_src_set_caps(GST_APP_SRC(source), caps);
    gst_caps_unref(caps);
    GstBuffer* buffer = nullptr;
    if (unixfd) {
      // FD-backed input also works on 1.24, whose unixfdsink cannot pool ordinary memory.
      char name[] = "/tmp/cam-bridge-copy-pixels-XXXXXX";
      const int fd = mkstemp(name);
      require(fd >= 0, "pixel fd creation failed");
      unlink(name);
      require(write(fd, data.data(), data.size()) == static_cast<ssize_t>(data.size()), "pixel write failed");
      GstAllocator* allocator = gst_fd_allocator_new();
      GstMemory* mem = gst_fd_allocator_alloc(allocator, fd, data.size(), GST_FD_MEMORY_FLAG_NONE);
      gst_object_unref(allocator);
      buffer = gst_buffer_new();
      gst_buffer_append_memory(buffer, mem);
    } else {
      buffer = gst_buffer_new_allocate(nullptr, data.size(), nullptr);
      gst_buffer_fill(buffer, 0, data.data(), data.size());
    }
    GST_BUFFER_PTS(buffer) = seq++ * GST_SECOND / 30;
    GST_BUFFER_OFFSET(buffer) = 17;
    GST_BUFFER_OFFSET_END(buffer) = stamp;
    require(gst_app_src_push_buffer(GST_APP_SRC(source), buffer) == GST_FLOW_OK, "producer push failed");
  }
};

std::shared_ptr<rclcpp_components::NodeFactory> factory_of(class_loader::ClassLoader& loader, const std::string& component) {
  for (const auto& name : loader.getAvailableClasses<rclcpp_components::NodeFactory>()) {
    if (name.find(component) != std::string::npos) return loader.createInstance<rclcpp_components::NodeFactory>(name);
  }
  throw std::runtime_error(component + " factory unavailable");
}

// A bridge that cannot connect must end its process. An exception is not enough: the component container
// catches it and lives on without a node. In a child process, and before this one starts any thread.
void start_failure_checks(const char* library) {
  for (const char* component : {"CamHeaderBridge", "CamUnixfdBridge"}) {
    for (bool dead_socket : {false, true}) {
      const std::string path = "/tmp/cam-bridge-start-" + std::to_string(getpid());
      if (dead_socket) {
        sockaddr_un address{};
        address.sun_family = AF_UNIX;
        path.copy(address.sun_path, sizeof(address.sun_path) - 1);
        const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        require(fd >= 0 && bind(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) == 0, "cannot bind " + path);
        close(fd);
      }
      const pid_t child = fork();
      if (child == 0) {
        try {
          gst_init(nullptr, nullptr);
          rclcpp::init(0, nullptr);
          class_loader::ClassLoader loader(library);
          rclcpp::NodeOptions options;
          options.parameter_overrides({rclcpp::Parameter("socket_path", path)});
          auto bridge = factory_of(loader, component)->create_node_instance(options);
          _exit(70);
        } catch (const std::exception& error) {
          std::cerr << error.what() << '\n';
          _exit(71);
        }
      }
      int status = 0;
      require(child > 0 && waitpid(child, &status, 0) == child, "no child process");
      unlink(path.c_str());
      require(WIFEXITED(status) && WEXITSTATUS(status) == EXIT_FAILURE,
              std::string(component) + (dead_socket ? " on a dead socket" : " without a socket") +
              ": ended with status " + std::to_string(status) + " instead of exiting 1");
    }
  }
}

void component_checks(class_loader::ClassLoader& loader, bool unixfd) {
  Producer producer(unixfd);  // outlives the bridge; stopping the writer first intentionally exits it
  const auto until = std::chrono::steady_clock::now() + 3s;
  while (access(producer.path.c_str(), F_OK) != 0 && std::chrono::steady_clock::now() < until)
    std::this_thread::sleep_for(10ms);
  require(access(producer.path.c_str(), F_OK) == 0, "producer socket unavailable");
  const std::string component = unixfd ? "CamUnixfdBridge" : "CamHeaderBridge";
  auto factory = factory_of(loader, component);
  rclcpp::NodeOptions options;
  options.parameter_overrides({rclcpp::Parameter("socket_path", producer.path),
      rclcpp::Parameter("topic", "/copy_test"), rclcpp::Parameter("frame_id", "copy_test_camera"),
      rclcpp::Parameter("idle_gate", false)});
  auto bridge = factory->create_node_instance(options);
  auto reader = std::make_shared<rclcpp::Node>("copy_test_reader");
  sensor_msgs::msg::Image::ConstSharedPtr latest;
  auto sub = reader->create_subscription<sensor_msgs::msg::Image>("/copy_test", rclcpp::SensorDataQoS(),
      [&](sensor_msgs::msg::Image::ConstSharedPtr msg) { latest = std::move(msg); });
  rclcpp::executors::SingleThreadedExecutor executor;
  executor.add_node(reader);
  executor.add_node(bridge.get_node_base_interface());
  uint64_t stamp = 1234567890123;
  auto stamp_of = [&] { return static_cast<uint64_t>(rclcpp::Time(latest->header.stamp).nanoseconds()); };
  auto send = [&](const Bytes& data, const Format& format, const Colors& how, bool accepted) {
    ++stamp;
    const auto deadline = std::chrono::steady_clock::now() + (accepted ? 3s : 200ms);
    do {
      producer.push(data, format.name, format.code, how, stamp);
      executor.spin_some();
      if (latest && stamp_of() == stamp) break;
      std::this_thread::sleep_for(5ms);
    } while (std::chrono::steady_clock::now() < deadline);
    const std::string what = component + " " + format.name + " " + (how.caps ? how.caps : "unlabelled") + ", " +
                             std::to_string(data.size()) + " bytes: ";
    if (!accepted) {
      require(!latest || stamp_of() != stamp, what + "published a short frame");
      return;
    }
    require(latest && stamp_of() == stamp, what + "not published");
    const bool grey = std::string(format.name) == "GRAY8", mosaic = std::string(format.name) == "rggb";
    const uint32_t step = grey || mosaic ? kW : kW * 3;
    require(latest->width == kW && latest->height == kH && latest->step == step && latest->data.size() == step * kH &&
            latest->encoding == (grey ? "mono8" : mosaic ? "bayer_rggb8" : "rgb8") && latest->is_bigendian == 0 &&
            latest->header.frame_id == "copy_test_camera", what + "wrong metadata");
    if (format.yuv) require(color_error(latest->data) <= 8, what + "colour error " + std::to_string(color_error(latest->data)));
    else require(latest->data == picture(format.name, how, false), what + "pixels changed");
  };
  for (const auto& format : kYuv) {
    for (const auto& how : kColors)
      for (bool padded : {true, false}) send(picture(format.name, how, padded), format, how, true);
    const auto retained = latest;  // remains valid through later mapping/recycling and publications
    auto data = picture(format.name, kColors[0], false);
    data.pop_back();
    send(data, format, kColors[0], false);
    require(color_error(retained->data) <= 8, "recycled input corrupted a retained ROS message");
  }
  std::vector<Format> direct{{"RGB", 7, false}, {"GRAY8", 1, false}};
  if (unixfd) direct.push_back({"rggb", 0, false});
  for (const auto& format : direct) {
    for (bool padded : {true, false}) send(picture(format.name, kColors[0], padded), format, kColors[0], true);
    auto data = picture(format.name, kColors[0], false);
    data.pop_back();
    send(data, format, kColors[0], false);
  }
  executor.remove_node(bridge.get_node_base_interface());
  executor.remove_node(reader);
}
}  // namespace

int main(int argc, char** argv) {
  try {
    require(argc == 2, "pass the component library path");
    start_failure_checks(argv[1]);
    gst_init(nullptr, nullptr);
    writer_checks();
    rclcpp::init(0, nullptr);
    class_loader::ClassLoader loader(argv[1]);
    component_checks(loader, false);
    GstElementFactory* unixfd = gst_element_factory_find("unixfdsink");
    if (unixfd) {
      gst_object_unref(unixfd);
      component_checks(loader, true);
    } else {
      std::cout << "unixfd integration unavailable on this GStreamer runtime\n";
    }
    rclcpp::shutdown();
    std::cout << "image copy tests passed\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    if (rclcpp::ok()) rclcpp::shutdown();
    return 1;
  }
}
