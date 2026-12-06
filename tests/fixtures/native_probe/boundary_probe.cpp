/*
 * Disposable REAPER extension for WF.SDK.01 and WF.SDK.02.
 *
 * This file is compiled only by scripts/test-native-boundary.py and installed into
 * a disposable resource directory.  It exposes two native probe surfaces:
 *
 *   Audio_RegHardwareHook / audio_hook_register_t.OnAudioBuffer
 *   passive hookcommand2
 *
 * The real-time audio callback touches only preallocated atomics.  It never logs,
 * allocates, performs I/O, calls REAPER APIs, or enters Lua.  Every report is
 * produced on the loading/main thread or at unload.
 */

#include "reaper_plugin.h"

#define REAPERAPI_IMPLEMENT
#define REAPERAPI_MINIMAL
#define REAPERAPI_WANT_Audio_RegHardwareHook
#define REAPERAPI_WANT_GetAppVersion
#define REAPERAPI_WANT_GetExePath
#define REAPERAPI_WANT_GetOS
#define REAPERAPI_WANT_GetResourcePath
#define REAPERAPI_WANT_plugin_register
#include "reaper_plugin_functions.h"

#include <atomic>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
#endif

static_assert(std::atomic<uint64_t>::is_always_lock_free,
              "The audio callback requires lock-free 64-bit atomics.");

namespace {

constexpr unsigned kSnapshotCapacity = 8192;

std::atomic<uint64_t> g_load_calls{0};
std::atomic<uint64_t> g_unload_calls{0};
std::atomic<uint64_t> g_main_thread{0};
std::atomic<uint64_t> g_audio_thread{0};
std::atomic<uint64_t> g_pre_thread{0};
std::atomic<uint64_t> g_post_thread{0};
std::atomic<uint64_t> g_audio_thread_changes{0};
std::atomic<uint64_t> g_audio_enabled{0};
std::atomic<uint64_t> g_audio_registered{0};
std::atomic<uint64_t> g_audio_register_calls{0};
std::atomic<uint64_t> g_audio_register_success{0};
std::atomic<uint64_t> g_audio_deregister_calls{0};
std::atomic<uint64_t> g_audio_deregister_success{0};
std::atomic<uint64_t> g_pre_blocks{0};
std::atomic<uint64_t> g_post_blocks{0};
std::atomic<uint64_t> g_pre_frames{0};
std::atomic<uint64_t> g_post_frames{0};
std::atomic<uint64_t> g_min_frames{0};
std::atomic<uint64_t> g_max_frames{0};
std::atomic<uint64_t> g_last_frames{0};
std::atomic<uint64_t> g_srate_milli{0};
std::atomic<uint64_t> g_input_channels{0};
std::atomic<uint64_t> g_output_channels{0};

std::atomic<uint64_t> g_hook_calls{0};
std::atomic<uint64_t> g_hook_fixture_calls{0};
std::atomic<uint64_t> g_hook_thread{0};
std::atomic<uint64_t> g_hook_registered{0};
std::atomic<uint64_t> g_hook_register_calls{0};
std::atomic<uint64_t> g_hook_register_success{0};
std::atomic<uint64_t> g_hook_unregister_calls{0};
std::atomic<uint64_t> g_hook_unregister_success{0};
std::atomic<uint64_t> g_hook_last_command{0};
std::atomic<uint64_t> g_hook_last_section{0};
std::atomic<uint64_t> g_hook_last_value{0};
std::atomic<uint64_t> g_hook_last_value2{0};
std::atomic<uint64_t> g_hook_last_relative{0};
std::atomic<uint64_t> g_hook_last_hwnd{0};
std::atomic<uint64_t> g_action_registered{0};
std::atomic<uint64_t> g_action_command{0};
std::atomic<uint64_t> g_control_calls{0};
std::atomic<uint64_t> g_write_calls{0};
std::atomic<uint64_t> g_audio_api_available{0};

char g_probe_directory[1024] = {0};
bool g_plugins_registered = false;
bool g_audio_hook_initialized = false;
audio_hook_register_t g_audio_hook = {};
reaper_plugin_info_t* g_plugin_info = nullptr;
custom_action_register_t g_fixture_action = {
    0, "MCP_BOUNDARY_FIXTURE", "MCP native boundary passive hook fixture", nullptr};

constexpr int kControlAudioEnable = 1;
constexpr int kControlAudioDisable = 2;
constexpr int kControlWriteSnapshot = 3;
constexpr int kControlHookRegister = 4;
constexpr int kControlHookUnregister = 5;

uint64_t current_thread_token() {
#ifdef _WIN32
  return static_cast<uint64_t>(GetCurrentThreadId());
#else
  return static_cast<uint64_t>(reinterpret_cast<uintptr_t>(pthread_self()));
#endif
}

void atomic_max(std::atomic<uint64_t>& target, uint64_t value) {
  uint64_t previous = target.load(std::memory_order_relaxed);
  while (previous < value &&
         !target.compare_exchange_weak(previous, value, std::memory_order_relaxed)) {
  }
}

void atomic_min_nonzero(std::atomic<uint64_t>& target, uint64_t value) {
  if (value == 0) {
    return;
  }
  uint64_t previous = target.load(std::memory_order_relaxed);
  do {
    if (previous != 0 && previous <= value) {
      return;
    }
  } while (!target.compare_exchange_weak(previous, value, std::memory_order_relaxed));
}

void remember_thread(std::atomic<uint64_t>& slot, uint64_t token) {
  uint64_t expected = 0;
  slot.compare_exchange_strong(expected, token, std::memory_order_relaxed);
}

/*
 * Real-time callback.  The only operations below are atomic loads, stores,
 * compare-exchange and arithmetic.  Do not add logging, allocation, locks,
 * filesystem access, IPC or Lua here.
 */
void on_audio(bool is_post, int length, double sample_rate,
              audio_hook_register_t* registration) {
  if (g_audio_enabled.load(std::memory_order_relaxed) == 0) {
    return;
  }

  const uint64_t thread_token = current_thread_token();
  const uint64_t frames = length > 0 ? static_cast<uint64_t>(length) : 0;

  if (is_post) {
    g_post_blocks.fetch_add(1, std::memory_order_relaxed);
    g_post_frames.fetch_add(frames, std::memory_order_relaxed);
    remember_thread(g_post_thread, thread_token);
  } else {
    g_pre_blocks.fetch_add(1, std::memory_order_relaxed);
    g_pre_frames.fetch_add(frames, std::memory_order_relaxed);
    remember_thread(g_pre_thread, thread_token);
  }

  const uint64_t known_thread = g_audio_thread.load(std::memory_order_relaxed);
  if (known_thread == 0) {
    remember_thread(g_audio_thread, thread_token);
  } else if (known_thread != thread_token) {
    g_audio_thread_changes.fetch_add(1, std::memory_order_relaxed);
  }

  if (frames != 0) {
    g_last_frames.store(frames, std::memory_order_relaxed);
    atomic_max(g_max_frames, frames);
    atomic_min_nonzero(g_min_frames, frames);
  }
  if (sample_rate > 0.0) {
    g_srate_milli.store(static_cast<uint64_t>(sample_rate * 1000.0 + 0.5),
                        std::memory_order_relaxed);
  }
  if (registration != nullptr) {
    g_input_channels.store(static_cast<uint64_t>(registration->input_nch),
                           std::memory_order_relaxed);
    g_output_channels.store(static_cast<uint64_t>(registration->output_nch),
                            std::memory_order_relaxed);
  }
}

/*
 * Passive command hook.  It observes one fixture command, returns false so
 * normal dispatch continues, and never mutates the command.
 */
int hook_command2(KbdSectionInfo* section, int command, int value, int value2,
                  int relative_mode, HWND hwnd) {
  g_hook_calls.fetch_add(1, std::memory_order_relaxed);
  remember_thread(g_hook_thread, current_thread_token());
  g_hook_last_command.store(static_cast<uint64_t>(command), std::memory_order_relaxed);
  g_hook_last_section.store(section != nullptr ? static_cast<uint64_t>(section->uniqueID) : 0,
                            std::memory_order_relaxed);
  g_hook_last_value.store(static_cast<uint64_t>(value), std::memory_order_relaxed);
  g_hook_last_value2.store(static_cast<uint64_t>(value2), std::memory_order_relaxed);
  g_hook_last_relative.store(static_cast<uint64_t>(relative_mode), std::memory_order_relaxed);
  g_hook_last_hwnd.store(static_cast<uint64_t>(reinterpret_cast<uintptr_t>(hwnd)),
                         std::memory_order_relaxed);
  if (static_cast<uint64_t>(command) == g_action_command.load(std::memory_order_relaxed)) {
    g_hook_fixture_calls.fetch_add(1, std::memory_order_relaxed);
  }
  return 0;
}

int call_plugin_register(const char* name, void* value) {
  if (plugin_register != nullptr) {
    return plugin_register(name, value);
  }
  if (g_plugin_info != nullptr) {
    return g_plugin_info->Register(name, value);
  }
  return 0;
}

int register_hook() {
  g_hook_register_calls.fetch_add(1, std::memory_order_relaxed);
  if (g_hook_registered.load(std::memory_order_relaxed) != 0) {
    return 2;
  }
  const int ok = call_plugin_register("hookcommand2", reinterpret_cast<void*>(&hook_command2));
  if (ok != 0) {
    g_hook_registered.store(1, std::memory_order_relaxed);
    g_hook_register_success.fetch_add(1, std::memory_order_relaxed);
    return 1;
  }
  return 0;
}

int unregister_hook() {
  g_hook_unregister_calls.fetch_add(1, std::memory_order_relaxed);
  if (g_hook_registered.load(std::memory_order_relaxed) == 0) {
    return 2;
  }
  const int reported =
      call_plugin_register("-hookcommand2", reinterpret_cast<void*>(&hook_command2));
  // REAPER versions differ on the return value of a '-' registration.  The
  // unregister request was issued and the fixture no longer treats the hook as
  // installed; independent observation of callback cessation still requires a
  // real key/MIDI event.
  g_hook_registered.store(0, std::memory_order_relaxed);
  if (reported != 0) {
    g_hook_unregister_success.fetch_add(1, std::memory_order_relaxed);
  }
  return 1;
}

int enable_audio_hook() {
  g_audio_register_calls.fetch_add(1, std::memory_order_relaxed);
  if (g_audio_registered.load(std::memory_order_relaxed) != 0) {
    return 2;
  }
  if (Audio_RegHardwareHook == nullptr) {
    return 0;
  }
  const int ok = Audio_RegHardwareHook(true, &g_audio_hook);
  if (ok != 0) {
    g_audio_registered.store(1, std::memory_order_relaxed);
    g_audio_enabled.store(1, std::memory_order_relaxed);
    g_audio_register_success.fetch_add(1, std::memory_order_relaxed);
    return 1;
  }
  return 0;
}

int disable_audio_hook() {
  g_audio_deregister_calls.fetch_add(1, std::memory_order_relaxed);
  if (g_audio_registered.load(std::memory_order_relaxed) == 0) {
    return 2;
  }
  g_audio_enabled.store(0, std::memory_order_relaxed);
  if (Audio_RegHardwareHook == nullptr) {
    return 0;
  }
  const int ok = Audio_RegHardwareHook(false, &g_audio_hook);
  if (ok != 0) {
    g_audio_registered.store(0, std::memory_order_relaxed);
    g_audio_deregister_success.fetch_add(1, std::memory_order_relaxed);
    return 1;
  }
  return 0;
}

void append_text(char* output, size_t capacity, size_t& used, const char* format, ...) {
  if (used >= capacity - 1) {
    return;
  }
  va_list arguments;
  va_start(arguments, format);
  const int written = std::vsnprintf(output + used, capacity - used, format, arguments);
  va_end(arguments);
  if (written > 0) {
    used += static_cast<size_t>(written);
    if (used >= capacity) {
      used = capacity - 1;
    }
  }
}

void append_json_string(char* output, size_t capacity, size_t& used, const char* value) {
  append_text(output, capacity, used, "\"");
  if (value != nullptr) {
    for (const unsigned char* cursor = reinterpret_cast<const unsigned char*>(value);
         *cursor != 0; ++cursor) {
      const unsigned char character = *cursor;
      if (character == '"' || character == '\\') {
        append_text(output, capacity, used, "\\%c", character);
      } else if (character < 0x20) {
        append_text(output, capacity, used, "\\u%04x", static_cast<unsigned>(character));
      } else {
        append_text(output, capacity, used, "%c", character);
      }
    }
  }
  append_text(output, capacity, used, "\"");
}

const char* callback_thread_name() {
  const uint64_t audio_thread = g_audio_thread.load(std::memory_order_relaxed);
  if (audio_thread == 0) {
    return "unknown";
  }
  return audio_thread == g_main_thread.load(std::memory_order_relaxed) ? "main" : "audio";
}

const char* hook_thread_name() {
  const uint64_t hook_thread = g_hook_thread.load(std::memory_order_relaxed);
  if (hook_thread == 0) {
    return "unknown";
  }
  return hook_thread == g_main_thread.load(std::memory_order_relaxed) ? "main" : "other";
}

const char* snapshot_text(bool unloaded = false) {
  static char output[kSnapshotCapacity];
  size_t used = 0;
  output[0] = 0;

  append_text(output, sizeof(output), used, "{\"schema_version\":1,\"fixture\":\"native_probe\"");
  append_text(output, sizeof(output), used, ",\"unloaded\":%s", unloaded ? "true" : "false");
  append_text(output, sizeof(output), used, ",\"load_calls\":%llu,\"unload_calls\":%llu",
              static_cast<unsigned long long>(g_load_calls.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_unload_calls.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used, ",\"main_thread\":\"%llu\"",
              static_cast<unsigned long long>(g_main_thread.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used, ",\"audio_thread\":\"%llu\"",
              static_cast<unsigned long long>(g_audio_thread.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used, ",\"pre_thread\":\"%llu\"",
              static_cast<unsigned long long>(g_pre_thread.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used, ",\"post_thread\":\"%llu\"",
              static_cast<unsigned long long>(g_post_thread.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used, ",\"audio_thread_changes\":%llu",
              static_cast<unsigned long long>(g_audio_thread_changes.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used, ",\"callback_thread\":\"%s\"", callback_thread_name());
  append_text(output, sizeof(output), used, ",\"audio_enabled\":%s",
              g_audio_enabled.load(std::memory_order_relaxed) != 0 ? "true" : "false");
  append_text(output, sizeof(output), used, ",\"audio_registered\":%s",
              g_audio_registered.load(std::memory_order_relaxed) != 0 ? "true" : "false");
  append_text(output, sizeof(output), used, ",\"audio_api_available\":%s",
              g_audio_api_available.load(std::memory_order_relaxed) != 0 ? "true" : "false");
  append_text(output, sizeof(output), used,
              ",\"audio_register_calls\":%llu,\"audio_register_success\":%llu",
              static_cast<unsigned long long>(g_audio_register_calls.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_audio_register_success.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"audio_deregister_calls\":%llu,\"audio_deregister_success\":%llu",
              static_cast<unsigned long long>(g_audio_deregister_calls.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_audio_deregister_success.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"pre_blocks\":%llu,\"post_blocks\":%llu,\"pre_frames\":%llu,\"post_frames\":%llu",
              static_cast<unsigned long long>(g_pre_blocks.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_post_blocks.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_pre_frames.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_post_frames.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"min_frames\":%llu,\"max_frames\":%llu,\"last_frames\":%llu,\"srate_milli\":%llu",
              static_cast<unsigned long long>(g_min_frames.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_max_frames.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_last_frames.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_srate_milli.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"input_channels\":%llu,\"output_channels\":%llu",
              static_cast<unsigned long long>(g_input_channels.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_output_channels.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"hookcommand2_registered\":%s,\"hook_thread\":\"%llu\",\"hook_thread_name\":\"%s\"",
              g_hook_registered.load(std::memory_order_relaxed) != 0 ? "true" : "false",
              static_cast<unsigned long long>(g_hook_thread.load(std::memory_order_relaxed)),
              hook_thread_name());
  append_text(output, sizeof(output), used,
              ",\"hook_calls\":%llu,\"hook_fixture_calls\":%llu",
              static_cast<unsigned long long>(g_hook_calls.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_fixture_calls.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"hook_register_calls\":%llu,\"hook_register_success\":%llu"
              ",\"hook_unregister_calls\":%llu,\"hook_unregister_success\":%llu",
              static_cast<unsigned long long>(g_hook_register_calls.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_register_success.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_unregister_calls.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_unregister_success.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"hook_last_command\":%llu,\"hook_last_section\":%llu"
              ",\"hook_last_value\":%llu,\"hook_last_value2\":%llu"
              ",\"hook_last_relative\":%llu,\"hook_last_hwnd\":\"%llu\"",
              static_cast<unsigned long long>(g_hook_last_command.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_last_section.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_last_value.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_last_value2.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_last_relative.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_hook_last_hwnd.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used,
              ",\"action_registered\":%s,\"action_command\":%llu",
              g_action_registered.load(std::memory_order_relaxed) != 0 ? "true" : "false",
              static_cast<unsigned long long>(g_action_command.load(std::memory_order_relaxed)));
  append_text(output, sizeof(output), used, ",\"control_calls\":%llu,\"write_calls\":%llu",
              static_cast<unsigned long long>(g_control_calls.load(std::memory_order_relaxed)),
              static_cast<unsigned long long>(g_write_calls.load(std::memory_order_relaxed)));

  append_text(output, sizeof(output), used, ",\"host_version\":");
  append_json_string(output, sizeof(output), used, GetAppVersion != nullptr ? GetAppVersion() : "");
  append_text(output, sizeof(output), used, ",\"host_os\":");
  append_json_string(output, sizeof(output), used, GetOS != nullptr ? GetOS() : "");
  append_text(output, sizeof(output), used, ",\"executable_path\":");
  append_json_string(output, sizeof(output), used, GetExePath != nullptr ? GetExePath() : "");
  append_text(output, sizeof(output), used, ",\"resource_path\":");
  append_json_string(output, sizeof(output), used,
                     GetResourcePath != nullptr ? GetResourcePath() : "");
  append_text(output, sizeof(output), used, "}\n");
  return output;
}

bool write_text_file(const char* name, const char* content) {
  if (g_probe_directory[0] == 0) {
    return false;
  }
  char path[1200];
  const int length = std::snprintf(path, sizeof(path), "%s/%s", g_probe_directory, name);
  if (length <= 0 || static_cast<size_t>(length) >= sizeof(path)) {
    return false;
  }
  std::FILE* file = std::fopen(path, "wb");
  if (file == nullptr) {
    return false;
  }
  const size_t bytes = std::strlen(content);
  const bool written = std::fwrite(content, 1, bytes, file) == bytes;
  const bool closed = std::fclose(file) == 0;
  g_write_calls.fetch_add(1, std::memory_order_relaxed);
  return written && closed;
}

const char* snapshot_api() {
  g_main_thread.store(current_thread_token(), std::memory_order_relaxed);
  return snapshot_text(false);
}

int control_api(int operation) {
  g_control_calls.fetch_add(1, std::memory_order_relaxed);
  g_main_thread.store(current_thread_token(), std::memory_order_relaxed);
  switch (operation) {
    case kControlAudioEnable:
      return enable_audio_hook();
    case kControlAudioDisable:
      return disable_audio_hook();
    case kControlWriteSnapshot:
      return write_text_file("snapshot.json", snapshot_text(false)) ? 1 : 0;
    case kControlHookRegister:
      return register_hook();
    case kControlHookUnregister:
      return unregister_hook();
    default:
      return 0;
  }
}

void* snapshot_vararg(void** arguments, int count) {
  (void)arguments;
  (void)count;
  return reinterpret_cast<void*>(const_cast<char*>(snapshot_api()));
}

void* control_vararg(void** arguments, int count) {
  const int operation =
      count > 0 && arguments != nullptr
          ? static_cast<int>(reinterpret_cast<intptr_t>(arguments[0]))
          : -1;
  return reinterpret_cast<void*>(static_cast<intptr_t>(control_api(operation)));
}

const char kSnapshotDef[] =
    "const char*\0\0\0Return the native boundary probe snapshot as JSON.\0";
const char kControlDef[] =
    "int\0int\0operation\0Control the probe: 1 enable audio, 2 disable audio, "
    "3 write snapshot, 4 register hookcommand2, 5 unregister hookcommand2.\0";

bool register_plugin_surface() {
  if (g_plugin_info == nullptr) {
    return false;
  }
  bool ok = true;
  ok &= g_plugin_info->Register("API_MCPBoundarySnapshot",
                                reinterpret_cast<void*>(&snapshot_api)) != 0;
  ok &= g_plugin_info->Register("APIdef_MCPBoundarySnapshot",
                                reinterpret_cast<void*>(const_cast<char*>(kSnapshotDef))) != 0;
  ok &= g_plugin_info->Register("APIvararg_MCPBoundarySnapshot",
                                reinterpret_cast<void*>(&snapshot_vararg)) != 0;
  ok &= g_plugin_info->Register("API_MCPBoundaryControl",
                                reinterpret_cast<void*>(&control_api)) != 0;
  ok &= g_plugin_info->Register("APIdef_MCPBoundaryControl",
                                reinterpret_cast<void*>(const_cast<char*>(kControlDef))) != 0;
  ok &= g_plugin_info->Register("APIvararg_MCPBoundaryControl",
                                reinterpret_cast<void*>(&control_vararg)) != 0;
  g_plugins_registered = ok;
  return ok;
}

void unregister_plugin_surface() {
  call_plugin_register("-API_MCPBoundarySnapshot", reinterpret_cast<void*>(&snapshot_api));
  call_plugin_register("-APIdef_MCPBoundarySnapshot",
                       reinterpret_cast<void*>(const_cast<char*>(kSnapshotDef)));
  call_plugin_register("-APIvararg_MCPBoundarySnapshot",
                       reinterpret_cast<void*>(&snapshot_vararg));
  call_plugin_register("-API_MCPBoundaryControl", reinterpret_cast<void*>(&control_api));
  call_plugin_register("-APIdef_MCPBoundaryControl",
                       reinterpret_cast<void*>(const_cast<char*>(kControlDef)));
  call_plugin_register("-APIvararg_MCPBoundaryControl",
                       reinterpret_cast<void*>(&control_vararg));
}

void initialize_probe_directory() {
  const char* directory = std::getenv("MCP_BOUNDARY_PROBE_DIR");
  if (directory == nullptr || directory[0] == 0) {
    return;
  }
  std::snprintf(g_probe_directory, sizeof(g_probe_directory), "%s", directory);
}

void initialize_audio_hook() {
  if (g_audio_hook_initialized) {
    return;
  }
  std::memset(&g_audio_hook, 0, sizeof(g_audio_hook));
  g_audio_hook.OnAudioBuffer = &on_audio;
  g_audio_hook.userdata1 = nullptr;
  g_audio_hook.userdata2 = nullptr;
  g_audio_hook.input_nch = 0;
  g_audio_hook.output_nch = 0;
  g_audio_hook.GetBuffer = nullptr;
  g_audio_hook_initialized = true;
}

void register_fixture_action() {
  if (g_plugin_info == nullptr) {
    return;
  }
  const int command =
      g_plugin_info->Register("custom_action", reinterpret_cast<void*>(&g_fixture_action));
  if (command > 0) {
    g_action_command.store(static_cast<uint64_t>(command), std::memory_order_relaxed);
    g_action_registered.store(1, std::memory_order_relaxed);
  }
}

void unregister_fixture_action() {
  if (g_action_registered.load(std::memory_order_relaxed) == 0) {
    return;
  }
  call_plugin_register("-custom_action", reinterpret_cast<void*>(&g_fixture_action));
  g_action_registered.store(0, std::memory_order_relaxed);
}

}  // namespace

extern "C" REAPER_PLUGIN_DLL_EXPORT int REAPER_PLUGIN_ENTRYPOINT(
    REAPER_PLUGIN_HINSTANCE instance, reaper_plugin_info_t* information) {
  (void)instance;
  initialize_probe_directory();

  if (information != nullptr) {
    g_load_calls.fetch_add(1, std::memory_order_relaxed);
    g_main_thread.store(current_thread_token(), std::memory_order_relaxed);
    g_plugin_info = information;

    if (REAPERAPI_LoadAPI(information->GetFunc) != 0) {
      write_text_file("load_error.txt", "REAPERAPI_LoadAPI failed\n");
      return 0;
    }

    g_audio_api_available.store(Audio_RegHardwareHook != nullptr ? 1 : 0,
                                std::memory_order_relaxed);
    initialize_audio_hook();
    if (!register_plugin_surface()) {
      write_text_file("load_error.txt", "API registration failed\n");
      return 0;
    }
    register_fixture_action();
    register_hook();
    write_text_file("load.json", snapshot_text(false));
    return 1;
  }

  g_unload_calls.fetch_add(1, std::memory_order_relaxed);
  if (g_audio_registered.load(std::memory_order_relaxed) != 0) {
    disable_audio_hook();
  }
  if (g_hook_registered.load(std::memory_order_relaxed) != 0) {
    unregister_hook();
  }
  unregister_fixture_action();
  unregister_plugin_surface();
  write_text_file("unload.json", snapshot_text(true));
  g_plugin_info = nullptr;
  return 0;
}
