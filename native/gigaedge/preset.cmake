# No wake-word, microphone, ASR or TFLite in the Pulsar TTS/STT SDK bridge.
set(MODULES assistant_core common events features function_calling llm mcp mcp_http model personalization smart_home_ha synthesis_text tts web web_transport_curl)
set(TFLITE_ENABLED OFF)
set(ONNXRUNTIME_ENABLED ON)
set(USE_VITS_BACKEND ON)
set(USE_PRE_SYNTHESIZED_BACKEND OFF)
set(LLAMA_CPP_ENABLED ON)
