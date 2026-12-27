"""Keep the SDK runtime CPU check in sync with the Linux x86-64 GGML build."""
import sys
from pathlib import Path


def replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Review the updated GigaEdge CPU contract: {old[:80]}")
    return text.replace(old, new, 1)


def apply(root):
    cmake = root / "tools/dependencies/CMakeLists.txt"
    engine = root / "giga_edge/modules/llm/src/interpreter/engine/llama.cpp/engine.cpp"
    # GGML_NATIVE=OFF still enables BMI2 by default on a native x86 build.
    # Set the baseline explicitly after the upstream portable preset.
    marker = "    ExternalProject_Add(\n        dep_llama_cpp\n"
    flags = """    if(TARGET_OS STREQUAL "linux_x86_64")
        list(APPEND LLAMA_CPP_CMAKE_ARGS
            "-DGGML_NATIVE=OFF" "-DGGML_SSE42=ON" "-DGGML_BMI2=OFF"
            "-DGGML_AVX=OFF" "-DGGML_AVX2=OFF" "-DGGML_AVX512=OFF"
            "-DGGML_AVX_VNNI=OFF" "-DGGML_FMA=OFF" "-DGGML_F16C=OFF")
    endif()

"""
    build = replace(cmake.read_text(), marker, flags + marker)
    body = replace(engine.read_text(),
                   'return __builtin_cpu_supports("avx2") && __builtin_cpu_supports("fma");',
                   'return __builtin_cpu_supports("sse4.2") && __builtin_cpu_supports("popcnt");')
    body = replace(body, "AVX2 and FMA are required", "SSE4.2 and POPCNT are required")
    cmake.write_text(build)
    engine.write_text(body)


if __name__ == "__main__":
    apply(Path(sys.argv[1]))
