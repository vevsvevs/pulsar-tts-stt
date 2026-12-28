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




def shared(root):
    cmake = root / 'tools/dependencies/CMakeLists.txt'
    marker = '    ExternalProject_Add(\n        dep_llama_cpp\n'
    # Build the same pinned sources with matching public ABIs. The ELF loader
    # considers the x86-64-v3 directory only if CPU and OS support the full ISA.
    extra = """    list(APPEND LLAMA_CPP_CMAKE_ARGS "-DBUILD_SHARED_LIBS=ON")
    if(TARGET_OS STREQUAL "linux_x86_64")
        ExternalProject_Add(
            dep_pulsar_v3
            SOURCE_DIR "${DEPS_SOURCE_DIR}/llama.cpp"
            BINARY_DIR "/sdk/build-pulsar/v3"
            CMAKE_ARGS ${LLAMA_CPP_CMAKE_ARGS}
                "-DGGML_AVX=ON" "-DGGML_AVX2=ON" "-DGGML_FMA=ON"
                "-DGGML_F16C=ON" "-DGGML_BMI2=ON"
            BUILD_COMMAND ${CMAKE_COMMAND} --build . --target ggml-cpu --parallel 2
            INSTALL_COMMAND ""
        )
    else()
        # The Bookworm GCC 12 optimizer crashes on the pinned KleidiAI kernels.
        # Only this dependency is built natively without the cross-toolchain
        # that otherwise forcibly sets gcc and g++.
        list(FILTER LLAMA_CPP_CMAKE_ARGS EXCLUDE REGEX "^-DCMAKE_TOOLCHAIN_FILE=")
        list(APPEND LLAMA_CPP_CMAKE_ARGS "-DCMAKE_C_COMPILER=clang-19"
             "-DCMAKE_CXX_COMPILER=clang++-19" "-DCMAKE_ASM_COMPILER=clang-19")
    endif()

"""
    cmake.write_text(replace(cmake.read_text(), marker, extra + marker))


if __name__ == "__main__":
    if sys.argv[2] == "linux_x86_64":
        apply(Path(sys.argv[1]))
    shared(Path(sys.argv[1]))
