// A private length-framed PCM16 bridge to the official GigaEdge VITS interpreter.
// This process does not load the assistant, LLM, Piper, Silero Stress or ASR.
#include "giga_edge/modules/tts/interpreter/backends/vits/interpreter.h"
#include "giga_edge/modules/tts/interpreter/backends/vits/acoustic/voice_config.h"
#include <yaml-cpp/yaml.h>
#include "idle_trim.h"
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <sys/prctl.h>
#include <signal.h>
#include <vector>

namespace {
constexpr uint32_t kMaxTextBytes = 64000;
constexpr uint32_t kError = 0xffffffffu;
FILE* protocol = nullptr;
void WriteU32(uint32_t value) {
  unsigned char buffer[4];
  for (int i=0;i<4;i++) buffer[i]=static_cast<unsigned char>(value>>(8*i));
  if (fwrite(buffer,1,4,protocol)!=4) throw std::runtime_error("output closed");
}
void Finish(uint32_t status) { WriteU32(status); if (fflush(protocol)) throw std::runtime_error("output closed"); }
bool ReadU32(uint32_t& value) {
  unsigned char buffer[4];
  auto n=fread(buffer,1,4,stdin);
  if (!n && feof(stdin)) return false;
  if (n!=4) throw std::runtime_error("truncated request");
  value=0; for(int i=0;i<4;i++) value |= static_cast<uint32_t>(buffer[i])<<(8*i);
  return true;
}
void Audio(const std::vector<float>& chunk) {
  if (chunk.size()>24000*10) throw std::runtime_error("oversized chunk");
  // GigaEdge is much quieter than Alisa. Increase the previous gain by 35% (about +10.6 dB total), using one
  // gain for the whole native chunk, with headroom for 48 kHz resampling.
  // Never hard-clip individual samples or amplify silence/noise to full scale.
  float peak=0.f;
  for (float f:chunk) {
    if (!std::isfinite(f)) throw std::runtime_error("invalid sample");
    peak=std::max(peak,std::abs(f));
  }
  constexpr float kGain=3.39104664f, kCeiling=0.85f;
  const float gain=peak>0.f ? std::min(kGain,kCeiling/peak) : kGain;
  std::vector<unsigned char> bytes; bytes.reserve(chunk.size()*2);
  for (float f:chunk) {
    const auto sample=static_cast<int16_t>(std::lround(f*gain*32767.f));
    auto u=static_cast<uint16_t>(sample);
    bytes.push_back(static_cast<unsigned char>(u)); bytes.push_back(static_cast<unsigned char>(u>>8));
  }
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
int main(int argc,char** argv) {
  auto parent=getppid();
  if(parent==1||prctl(PR_SET_PDEATHSIG,SIGKILL)||getppid()!=parent) return 1;
  // SDK diagnostics must never corrupt the binary stream or expose user text.
  int fd=dup(STDOUT_FILENO); if(fd<0) return 1;
  protocol=fdopen(fd,"wb"); if(!protocol || dup2(STDERR_FILENO,STDOUT_FILENO)<0) return 1;
  try {
    if(argc!=3) throw std::runtime_error("usage: bridge model-directory threads");
    int threads=std::stoi(argv[2]); if(threads<1 || threads>16) throw std::runtime_error("invalid thread count");
    auto root=std::filesystem::canonical(argv[1]);
    auto params=giga_edge::ParseConfig<giga_edge::VitsTtsInterpreterParams>(Params(root,threads));
    auto reader=giga_edge::CreateDataReader(root.string());
    const auto config=giga_edge::vits::ReadVoiceConfig(reader,params.acoustic.models_path+"/voice.json");
    if(config.sample_rate!=24000 || !params.voices.count("voice_1") || !params.voices.count("voice_2")) throw std::runtime_error("unexpected voice package");
    giga_edge::VitsTtsInterpreter tts;
    if(!tts.Initialize(params,reader,nullptr) || !tts.IsReady()) throw std::runtime_error("VITS load failed");
    Finish(static_cast<uint32_t>(config.sample_rate));
    uint32_t size=0, voice=0;
    IdleTrim idle_trim;
    while(true) {
      idle_trim.BeforeRead();
      if(!ReadU32(size)) break;
      if(size>kMaxTextBytes || !ReadU32(voice) || voice<1 || voice>2) throw std::runtime_error("invalid request");
      std::string text(size,'\0'); if(fread(text.data(),1,size,stdin)!=size) throw std::runtime_error("truncated text");
      try {
        if(!tts.SetVoice(voice==1?"voice_1":"voice_2") || !tts.StartSynthesis(text)) throw std::runtime_error("VITS start failed");
        for(unsigned n=0;!tts.IsFinished();++n) {
          if(n>200000) throw std::runtime_error("too many synthesis steps");
          Audio(tts.GetAudioChunk());
        }
        tts.StopSynthesis(); Finish(0);
      } catch(const std::exception&) { tts.StopSynthesis(); Finish(kError); }
    }
    return 0;
  } catch(const std::exception&) { std::cerr<<"Pulsar GigaEdge VITS bridge failed\n"; return 1; }
}
