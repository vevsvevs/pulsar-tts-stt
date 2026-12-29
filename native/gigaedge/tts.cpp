// A private length-framed PCM16 bridge to the official GigaEdge VITS interpreter.
// This process does not load the assistant, LLM, Piper, Silero Stress or ASR.
#include "giga_edge/modules/tts/interpreter/backends/vits/interpreter.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/acoustic/voice_config.h"
#include "giga_edge/modules/model/backends/onnxruntime/onnx_environment.h"
#include <yaml-cpp/yaml.h>
#include <map>
#include <memory>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <malloc.h>
#include <new>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <sys/prctl.h>
#include <signal.h>
#include <vector>
#include "speech_dynamics.h"
#include "text_frontend.h"
#include "prepared_acoustic.h"

namespace {
constexpr uint32_t kMaxTextBytes = 64000;
constexpr uint32_t kError = 0xffffffffu;
// Reserved words outside the valid PCM byte range. These also make
// startup failures distinguishable without forwarding private SDK stderr.
// Keep in sync with runtime/gigaedge_tts.py. The text protocol is separate.
enum TtsFailure : uint32_t {
  kConfig = 0xffff0001u, kVoice = 0xffff0002u, kModel = 0xffff0003u,
  kSymbols = 0xffff0004u, kStart = 0xffff0005u, kInference = 0xffff0006u,
  kPcm = 0xffff0007u, kStepLimit = 0xffff0008u, kMemory = 0xffff0009u,
  kReset = 0xffff000au,
};
FILE* protocol = nullptr;
void WriteU32(uint32_t value) {
  unsigned char buffer[4];
  for (int i=0;i<4;i++) buffer[i]=static_cast<unsigned char>(value>>(8*i));
  if (fwrite(buffer,1,4,protocol)!=4) throw std::runtime_error("output closed");
}
void Finish(uint32_t status) { WriteU32(status); if (fflush(protocol)) throw std::runtime_error("output closed"); }
void WriteText(const std::string& output) {
  if (output.size()>262144) throw std::runtime_error("oversized normalized text");
  WriteU32(static_cast<uint32_t>(output.size()));
  if (!output.empty() && fwrite(output.data(),1,output.size(),protocol)!=output.size())
    throw std::runtime_error("output closed");
  if (fflush(protocol)) throw std::runtime_error("output closed");
}
bool ReadU32(uint32_t& value) {
  unsigned char buffer[4];
  auto n=fread(buffer,1,4,stdin);
  if (!n && feof(stdin)) return false;
  if (n!=4) throw std::runtime_error("truncated request");
  value=0; for(int i=0;i<4;i++) value |= static_cast<uint32_t>(buffer[i])<<(8*i);
  return true;
}
void Audio(const std::vector<float>& chunk, pulsar::SpeechDynamics& dynamics) {
  if (chunk.size()>24000*10) throw std::runtime_error("oversized chunk");
  std::vector<unsigned char> bytes; bytes.reserve(chunk.size()*2);
  dynamics.Process(chunk,[&](float f) {
    const auto sample=static_cast<int16_t>(std::lround(f*32767.f));
    auto u=static_cast<uint16_t>(sample);
    bytes.push_back(static_cast<unsigned char>(u)); bytes.push_back(static_cast<unsigned char>(u>>8));
  });
  if (bytes.empty()) return;
  WriteU32(static_cast<uint32_t>(bytes.size()));
  if (fwrite(bytes.data(),1,bytes.size(),protocol)!=bytes.size() || fflush(protocol)) throw std::runtime_error("output closed");
}
YAML::Node Params(const std::filesystem::path& root,int threads) {
  const auto graph=YAML::LoadFile((root/"config.yaml").string());
  for (const auto& node:graph["nodes"]) {
    if (node["type"].as<std::string>()!="tts_streaming_audio_output") continue;
    auto params=YAML::Clone(node["params"]["tts_interpreter_params"]);
    if (node["params"]["backend_type"].as<std::string>()!="vits" || !params.IsMap()) throw std::runtime_error("expected VITS config");
    for (const auto* key:{"models_path","text_path"}) {
      auto p=std::filesystem::path(params[key].as<std::string>());
      if (p.is_absolute()) throw std::runtime_error("absolute model path");
      for(const auto& part:p) if(part=="..") throw std::runtime_error("unsafe model path");
    }
    params.remove("onnx_environment"); // standalone private ONNX environment
    params["threads"]=threads;
    params["local_debug_enabled"]=false;
    params["max_text_chars"]=64000;
    return params;
  }
  throw std::runtime_error("VITS node missing");
}
}
// Standalone experiment entry point. Identical SDK rules/dictionaries and
// stress sessions, without loading even one acoustic ONNX model.
int RunTextFrontend(const std::filesystem::path& directory, const std::string& stages="", int threads=1) {
  auto root = std::filesystem::canonical(directory);
  auto params = giga_edge::ParseConfig<giga_edge::VitsTtsInterpreterParams>(Params(root, threads));
  auto reader = giga_edge::CreateDataReader(root.string());
  pulsar::TextFrontend frontend(params, reader, stages, threads);
  Finish(0x47465431u); // "GFT1" readiness
  uint32_t size = 0;
  while (ReadU32(size)) {
    if (!size || size > 262144) throw std::runtime_error("invalid text input");
    std::string input(size, '\0');
    if (fread(input.data(), 1, size, stdin) != size) throw std::runtime_error("truncated text");
    try {
      std::string output;
      if (stages.empty()) output = frontend.Normalize(input);
      else if (input[0]=='N') output = frontend.Normalized(std::string_view(input).substr(1));
      else if (input[0]=='S') output = frontend.Stressed(std::string_view(input).substr(1));
      else if (input[0]=='F') output = frontend.Foreign(std::string_view(input).substr(1));
      else throw std::runtime_error("bad text stage");
      WriteText(output);
    } catch (const std::exception&) {
      Finish(kError);
      return 1;
    }
  }
  return 0;
}

int main(int argc,char** argv) {
  auto parent=getppid();
  if(parent==1||prctl(PR_SET_PDEATHSIG,SIGKILL)||getppid()!=parent) return 1;
  // SDK diagnostics must never corrupt the binary stream or expose user text.
  int fd=dup(STDOUT_FILENO); if(fd<0) return 1;
  protocol=fdopen(fd,"wb"); if(!protocol || dup2(STDERR_FILENO,STDOUT_FILENO)<0) return 1;
  uint32_t startup = 0;
  try {
    auto thread_count=[](const char* value) {
      size_t used=0; int threads=std::stoi(value,&used);
      if(used!=std::string(value).size() || threads<1 || threads>16)
        throw std::runtime_error("invalid thread count");
      return threads;
    };
    if((argc==3 || argc==4) && std::string(argv[1])=="--frontend")
      return RunTextFrontend(argv[2],"",argc==4 ? thread_count(argv[3]) : 1);
    if((argc==4 || argc==5) && std::string(argv[1])=="--frontend-stages") {
      const std::string stages=argv[3];
      if(stages.empty() || stages.find_first_not_of("nfs")!=std::string::npos) throw std::runtime_error("invalid stages");
      return RunTextFrontend(argv[2], stages, argc==5 ? thread_count(argv[4]) : 1);
    }
    const bool acoustic_only=argc==4 && std::string(argv[1])=="--acoustic";
    const bool shared=(argc==4 || argc==5) && std::string(argv[1])=="--shared";
    if(argc!=3 && !acoustic_only && !shared) throw std::runtime_error("usage: bridge model-directory threads");
    startup=kConfig;
    const int threads=thread_count(argv[acoustic_only || shared ? 3 : 2]);
    auto root=std::filesystem::canonical(argv[acoustic_only || shared ? 2 : 1]);
    auto params=giga_edge::ParseConfig<giga_edge::VitsTtsInterpreterParams>(Params(root,threads));
    auto reader=giga_edge::CreateDataReader(root.string());
    startup=kVoice;
    const auto config=giga_edge::vits::ReadVoiceConfig(reader,params.acoustic.models_path+"/voice.json");
    if(config.sample_rate!=24000 || !params.voices.count("voice_1") || !params.voices.count("voice_2")) throw std::runtime_error("unexpected voice package");
    startup=kModel;
    // The VITS submodels run sequentially. Give them one intra-op pool for
    // this worker instead of a separate set of runnable threads per session.
    // The pool must outlive the interpreter and every attached session.
    std::map<std::string, giga_edge::EnvironmentPtr> pools;
    auto tts=std::make_unique<giga_edge::VitsTtsInterpreter>();
    auto open_text=[&]() {
      if(!tts->PulsarOpenText(params,reader,nullptr) || tts->IsReady())
        throw std::runtime_error("VITS text load failed");
    };
    std::unique_ptr<giga_edge::vits::AcousticModel> acoustic;
    if(shared) {
      // The first Ort::Env fixes the global pool for the entire process.
      // Create it before the text model opens its own per-session pool.
      // Keep the environment (no weights) alive across acoustic unloads.
      pools.emplace("pulsar_vits",
                    std::make_shared<giga_edge::OnnxEnvironment>(giga_edge::OnnxEnvironmentParams{threads,1}));
      params.stress.pulsar_threads=argc==5 ? thread_count(argv[4]) : 1;
      open_text();
    } else if(acoustic_only) {
      params.acoustic.onnx_environment="pulsar_vits";
      pools.emplace(params.acoustic.onnx_environment,
                    std::make_shared<giga_edge::OnnxEnvironment>(giga_edge::OnnxEnvironmentParams{threads,1}));
      acoustic=std::make_unique<giga_edge::vits::AcousticModel>(params.acoustic,reader,&pools);
    } else if(!tts->Initialize(params,reader,nullptr) || !tts->IsReady()) throw std::runtime_error("VITS load failed");
    startup=0;
    // Older Dev overlays use a bridge supporting only attach and detach.
    // Announce the extended control protocol only to a requesting parent.
    uint32_t ready=static_cast<uint32_t>(config.sample_rate);
    if(shared && std::getenv("PULSAR_SDK_IDLE")) ready |= (1u<<30);
    Finish(ready);
    uint32_t size=0, voice=0;
    while(ReadU32(size)) {
      if(size>kMaxTextBytes || !ReadU32(voice) || (shared ? voice>6 : (voice<1 || voice>2)))
        throw std::runtime_error("invalid request");
      std::string text(size,'\0'); if(fread(text.data(),1,size,stdin)!=size) throw std::runtime_error("truncated text");
      // The private parent sends commands between requests, never in the
      // middle of PCM. Only ids 1 and 2 can originate from a voice request.
      if(shared && voice==5) {
        startup=kReset;
        if(size) throw std::runtime_error("invalid suspend");
        // Destroy the complete interpreter, including text and dictionaries.
        // Only the SDK process, reader and common thread pool survive.
        tts.reset();
        malloc_trim(0);
        startup=0;
        Finish(0);
        continue;
      }
      if(shared && voice==6) {
        startup=kModel;
        if(size) throw std::runtime_error("invalid resume");
        if(!tts) {
          tts=std::make_unique<giga_edge::VitsTtsInterpreter>();
          open_text();
        }
        startup=0;
        Finish(0);
        continue;
      }
      if(!tts) throw std::runtime_error("suspended VITS interpreter");
      if(shared && voice==0) {
        startup=kSymbols;
        auto output=tts->PulsarText(text);
        startup=0;
        WriteText(output);
        continue;
      }
      if(shared && voice==3) {
        startup=kModel;
        if(!tts->IsReady()) {
          if(!text.empty() && (text.find('\0')!=std::string::npos || !std::filesystem::path(text).is_absolute()))
            throw std::runtime_error("invalid acoustic path");
          auto folder=text.empty() ? root : std::filesystem::canonical(text);
          auto selected=giga_edge::ParseConfig<giga_edge::VitsTtsInterpreterParams>(Params(folder,threads));
          selected.acoustic.onnx_environment="pulsar_vits";
          tts->PulsarAttach(selected.acoustic,giga_edge::CreateDataReader(folder.string()),&pools);
        }
        startup=0;
        Finish(0);
        continue;
      }
      if(shared && voice==4) {
        startup=kReset;
        if(size) throw std::runtime_error("invalid detach");
        tts->PulsarDetach();
        malloc_trim(0);
        startup=0;
        Finish(0);
        continue;
      }
      TtsFailure stage=kSymbols;
      try {
        pulsar::SpeechDynamics dynamics(voice);
        if(acoustic_only) {
          const auto prepared=pulsar::Prepared(text, config.alphabet);
          if(prepared.words.empty()) { Finish(0); continue; }
          stage=kStart;
          acoustic->Start(prepared,params.voices.at(voice==1?"voice_1":"voice_2"));
        } else {
          stage=kStart;
          if(!tts->SetVoice(voice==1?"voice_1":"voice_2") || !tts->StartSynthesis(text))
            throw std::runtime_error("VITS start failed");
        }
        stage=kInference;
        for(unsigned n=0;!(acoustic ? acoustic->Finished() : tts->IsFinished());++n) {
          if(n>200000) { Finish(kStepLimit); return 1; }
          const auto chunk=acoustic ? acoustic->NextChunk() : tts->GetAudioChunk();
          stage=kPcm;
          Audio(chunk,dynamics);
          stage=kInference;
        }
        stage=kReset;
        if(acoustic) acoustic->Reset(); else tts->StopSynthesis();
        Finish(0);
      } catch(const std::bad_alloc&) {
        Finish(kMemory);
        return 1;
      } catch(const std::exception&) {
        // Treat the channel as consumed on failure. Never replay a partial utterance.
        Finish(stage);
        return 1;
      }
    }
    return 0;
  } catch(const std::bad_alloc&) {
    if(startup) Finish(kMemory);
  } catch(const std::exception& error) {
    const char* report=std::getenv("PULSAR_LAB_MODEL_ERROR");
    if(startup==kModel && report && std::string(report)=="1")
      std::cerr << "PULSAR_LAB_MODEL_ERROR " << error.what() << std::endl;
    if(startup) Finish(startup);
  }
  return 1;
}
