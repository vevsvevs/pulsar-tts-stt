// Minimal text-only host of GigaEdge's official function-calling graph.
// MCP resolution and tool execution remain inside the pinned SDK.
#include "giga_edge/lib/model_layout/model_layout.h"
#include "giga_edge/lib/runtime_manager/runtime_manager.h"
#include "giga_edge/modules/assistant_core/contracts/types.h"
#include "giga_edge/modules/mcp/capability.h"
#include "giga_edge/modules/mcp_http/http_connection.h"
#include "giga_edge/modules/web_transport_curl/curl_web_transport.h"
#include "giga_edge/nodes/registration.h"
#include <yaml-cpp/yaml.h>
#include <any>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <mutex>
#include <new>
#include <optional>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_set>
#include <signal.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <cstring>
#include <unistd.h>

extern "C" void pulsar_prepare_scene(int fd);
extern "C" int pulsar_scene_result();
extern "C" void pulsar_cancel_scene();

namespace {
using namespace giga_edge;
using namespace std::chrono_literals;
enum class Deadline { Turn = 74, Graph = 75 };
FILE* protocol = nullptr;
constexpr uint32_t kReady=0x47454331u;
void WriteU32(uint32_t value) {
  unsigned char b[4]; for (int i=0;i<4;i++) b[i]=static_cast<unsigned char>(value>>(8*i));
  if(fwrite(b,1,4,protocol)!=4) throw std::runtime_error("protocol closed");
}
bool ReadU32(uint32_t& value) {
  unsigned char b[4]; auto n=fread(b,1,4,stdin);
  if(!n && feof(stdin)) return false;
  if(n!=4) throw std::runtime_error("truncated request");
  value=0; for(int i=0;i<4;i++) value|=static_cast<uint32_t>(b[i])<<(8*i);
  return true;
}
void Finish() { if(fflush(protocol)) throw std::runtime_error("protocol closed"); }
// Only fixed four-byte milestones are allowed on the private startup channel.
// Flush before each operation so even a fatal signal leaves the last stage.
void Phase(const char (&tag)[5]) {
  if(fwrite(tag,1,4,protocol)!=4) throw std::runtime_error("protocol closed");
  Finish();
}
std::string Trim(std::string text) {
  auto first=text.find_first_not_of(" \t\r\n"); if(first==std::string::npos) return {};
  return text.substr(first,text.find_last_not_of(" \t\r\n")-first+1);
}
bool Ends(const std::string& text,const std::string& marker) {
  return text.size()>=marker.size() && text.compare(text.size()-marker.size(),marker.size(),marker)==0;
}
void Reply(uint32_t status, std::string text) {
  if(text.empty()) { status=0; text="Не удалось обработать запрос."; }
  if(text.size()>64000) throw std::runtime_error("oversized reply");
  WriteU32(status); WriteU32(static_cast<uint32_t>(text.size()));
  if(fwrite(text.data(),1,text.size(),protocol)!=text.size()) throw std::runtime_error("protocol closed");
  Finish();
}
void Configure(const std::filesystem::path& dir, int threads) {
  auto path=dir/"function_calling/model/config.yaml";
  YAML::Node graph=YAML::LoadFile(path.string());
  bool llm=false, catalog=false;
  for(auto node:graph["nodes"]) {
    if(!node["params"] || !node["params"].IsMap()) continue;
    auto params=node["params"];
    params["local_debug_enabled"]=false;
    std::string type=node["type"].as<std::string>();
    if(type=="llm_generate") {
      llm=true;
      params["debug_dump_prompt"]=false;
      params["llm_interpreter_params"]["n_threads"]=threads;
      params["llm_interpreter_params"]["n_threads_batch"]=threads;
      // Keep exactly the same weights and inference parameters; map GGUF
      // rather than duplicating the filesystem cache in anonymous memory.
      params["llm_interpreter_params"]["use_mmap"]=true;
    } else if(type=="ha_catalog") {
      catalog=true;
      // The pinned SDK emits a static room by default. Keep its catalog
      // and tool resolver, but supply the persona room from each HA turn.
      if(node["outputs"]["current_room"].as<std::string>()!="speaker_room")
        throw std::runtime_error("unexpected room graph");
      node["outputs"].remove("current_room");
      params["current_room"]="";
    }
  }
  if(!llm || !catalog) throw std::runtime_error("invalid pinned function calling graph");
  std::ofstream out(path);
  out<<graph;
  if(!out) throw std::runtime_error("cannot configure graph");
}

// The parent lends just the selected anonymous file, including for rooms
// discovered after startup. A missing cache never prevents normal SDK warmup.
int ReceiveScene() {
  const char* channel=std::getenv("PULSAR_SCENE_CHANNEL");
  if(!channel) throw std::runtime_error("missing scene channel");
  alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int))]{};
  char marker;
  iovec data{&marker,1};
  msghdr msg{};
  msg.msg_iov=&data; msg.msg_iovlen=1;
  msg.msg_control=control; msg.msg_controllen=sizeof(control);
  if(recvmsg(std::stoi(channel),&msg,MSG_CMSG_CLOEXEC|MSG_DONTWAIT)!=1 ||
     (msg.msg_flags & (MSG_TRUNC|MSG_CTRUNC))) throw std::runtime_error("missing scene");
  auto header=CMSG_FIRSTHDR(&msg);
  if(!header || header->cmsg_level!=SOL_SOCKET || header->cmsg_type!=SCM_RIGHTS ||
     header->cmsg_len!=CMSG_LEN(sizeof(int))) throw std::runtime_error("invalid scene");
  int fd;
  std::memcpy(&fd,CMSG_DATA(header),sizeof(fd));
  return fd;
}

int Run(const std::filesystem::path& model, int threads, const std::string& url,
        std::string gender, const std::string& pronoun) {
  const char* token=std::getenv("GIGA_EDGE_HA_TOKEN");
  if(!token || !*token) throw std::runtime_error("MCP token missing");
  Phase("CONF");
  Configure(model, threads);
  Phase("LAYO");
  EnsureNodesRegistered();
  const auto layout=ReadModelLayout(model);
  std::mutex mutex;
  std::optional<AssistantResult> completed;
  bool armed=false;
  Phase("LOAD");
  RuntimeManager manager(layout.core,layout.parts,{},{});
  if(!manager.InitialUpdateState().inactive_versions.empty()) throw std::runtime_error("graph failed");
  auto runtime=manager.Model();
  std::unordered_set<std::string> fed={"text","follow_up","cancel","dialogue_reset","speech_synthesized","gender","pronoun","speaker_room"};
  const auto& names=runtime->InputNames();
  if(std::unordered_set<std::string>(names.begin(),names.end())!=fed) throw std::runtime_error("unexpected input graph");
  Phase("LINK");
  auto transport=web_transport_curl::CreateCurlWebTransport(url);
  if(!transport) throw std::runtime_error("curl transport missing");
  mcp_http::HttpConnectionOptions options;
  options.headers.emplace_back("Authorization",std::string("Bearer ")+token);
  auto house=mcp_http::CreateHttpConnection(transport,std::move(options));
  if(!house) throw std::runtime_error("MCP transport missing");
  auto capability=mcp::CreateMcpCapability(manager);
  manager.RegisterCapability<mcp::IMCPCapability>(capability);
  Phase("MCPI");
  capability->OnConnectionAdded("ha",house);
  const auto deadline=std::chrono::steady_clock::now()+15s;
  while(capability->GetServerIds().empty()) {
    if(std::chrono::steady_clock::now()>deadline) return 73;  // MCP registration timed out
    std::this_thread::sleep_for(20ms);
  }
  Phase("WARM");
  runtime->Subscribe<AssistantResult>({},"assistant_result",[&](const AssistantResult& result,const std::any&) {
    if(!result.is_final || result.request_id.empty() || result.finish_reason==StreamFinishReason::CANCELLED ||
       (result.status==AssistantStatus::OK && !result.tool_calls.empty())) return;
    std::lock_guard<std::mutex> guard(mutex);
    if(armed && !completed) completed=result;
  });
  int32_t tick_id=0;
  std::string room;
  auto tick=[&](std::string text="",bool reset=false,bool follow=false,bool warm=false) {
    ++tick_id;
    runtime->Push<std::string>({},"text",std::move(text),tick_id);
    runtime->Push<bool>({},"follow_up",follow,tick_id);
    runtime->Push<bool>({},"cancel",false,tick_id);
    runtime->Push<bool>({},"dialogue_reset",reset,tick_id);
    runtime->Push<bool>({},"speech_synthesized",warm,tick_id);
    runtime->Push<std::string>({},"gender",gender,tick_id);
    runtime->Push<std::string>({},"pronoun",pronoun,tick_id);
    runtime->Push<std::string>({},"speaker_room",room,tick_id);
    std::this_thread::sleep_for(50ms);
  };
  auto drain=[&] {
    auto until=std::chrono::steady_clock::now()+5s;
    while(!runtime->Empty()) {
      if(std::chrono::steady_clock::now()>until) throw Deadline::Graph;
      std::this_thread::sleep_for(10ms);
    }
  };
  tick("",true); drain();
  WriteU32(kReady); Finish();
  uint32_t size=0, flags=0, room_size=0;
  while(ReadU32(size)) {
    if(size>64000 || !ReadU32(flags) || flags>(size ? 3u : 7u) || !ReadU32(room_size) || room_size>1024) throw std::runtime_error("invalid request");
    // A zero length is a private control frame. No tool or user turn is armed.
    if(!size) {
      if(flags<4) throw std::runtime_error("invalid scene flags");
      gender=(flags&1) ? "male" : "female";
      const int scene=(flags&2) ? ReceiveScene() : -1;
      std::string next(room_size, '\0');
      if(fread(next.data(),1,room_size,stdin)!=room_size) throw std::runtime_error("truncated room");
      room=std::move(next);
      tick("",true); drain();
      pulsar_prepare_scene(scene);
      tick("",false,false,true);
      auto timeout=std::chrono::steady_clock::now()+120s;
      auto start=std::chrono::steady_clock::now()+3s;
      while(pulsar_scene_result()<=0 && std::chrono::steady_clock::now()<timeout) {
        if(!pulsar_scene_result() && std::chrono::steady_clock::now()>start) break;
        tick();
      }
      int result=pulsar_scene_result();
      pulsar_cancel_scene();
      drain();
      if(scene>=0 && result>0) close(scene);  // on timeout the parent retires the process
      WriteU32(result>0 ? static_cast<uint32_t>(result) : 0); Finish();
      continue;
    }
    std::string text(size,'\0');
    if(fread(text.data(),1,size,stdin)!=size) throw std::runtime_error("truncated request");
    room.resize(room_size);
    if(fread(room.data(),1,room_size,stdin)!=room_size) throw std::runtime_error("truncated room");
    if(flags&1) { tick("",true); drain(); }
    {
      std::lock_guard<std::mutex> guard(mutex);
      completed.reset(); armed=true;
    }
    tick(std::move(text),false,flags&2);
    auto until=std::chrono::steady_clock::now()+60s;
    std::optional<AssistantResult> result;
    for(;;) {
      {
        std::lock_guard<std::mutex> guard(mutex);
        if(completed) { result=std::move(completed); armed=false; break; }
      }
      if(std::chrono::steady_clock::now()>until) throw Deadline::Turn;
      tick();
    }
    drain();
    if(result->status!=AssistantStatus::OK ||
       result->finish_reason==StreamFinishReason::DECLINED ||
       result->finish_reason==StreamFinishReason::MAX_TOKENS) {
      Reply(0,"Не удалось обработать запрос.");
      continue;
    }
    std::string reply=Trim(result->text);
    const std::string marker="<await_user>";
    bool follow=Ends(reply,marker) || Ends(Trim(result->raw_text),marker);
    if(Ends(reply,marker)) reply=Trim(reply.substr(0,reply.size()-marker.size()));
    Reply(follow?2:1,reply);
  }
  house->close();
  capability->OnConnectionRemoved("ha");
  transport->Shutdown();
  return 0;
}
} // namespace

int main(int argc,char** argv) {
#if defined(__x86_64__)
  // Same baseline as portable_cpu.py. Report unsupported virtual CPUs before
  // loading any model or connecting to the local Assist adapter.
  if(!__builtin_cpu_supports("sse4.2") || !__builtin_cpu_supports("popcnt")) return 72;
#endif
  auto parent=getppid();
  const char* owner=std::getenv("PULSAR_AGENT_PARENT");
  if((owner ? std::to_string(parent)!=owner : parent==1) ||
     prctl(PR_SET_PDEATHSIG,SIGKILL) || getppid()!=parent) return 1;
  int fd=dup(STDOUT_FILENO);
  if(fd<0) return 1;
  protocol=fdopen(fd,"wb"); if(!protocol || dup2(STDERR_FILENO,STDOUT_FILENO)<0) return 1;
  try {
    if(argc!=5 && argc!=6) throw std::runtime_error("invalid parameters");
    int threads=std::stoi(argv[2]);
    if(threads<1 || threads>16) throw std::runtime_error("invalid thread count");
    std::string gender=argv[4], pronoun=argc==6 ? argv[5] : "formal";
    if((gender!="male" && gender!="female") || (pronoun!="formal" && pronoun!="informal"))
      throw std::runtime_error("unknown persona");
    return Run(argv[1],threads,argv[3],gender,pronoun);
  } catch(Deadline failure) {
    return static_cast<int>(failure);
  } catch(const std::bad_alloc&) {
    return 71;  // Failed allocation, distinct from a signal or a cgroup OOM kill.
  } catch(const std::exception&) {
    std::cerr<<"Pulsar GigaEdge conversation bridge failed\n";
    return 1;
  }
}
