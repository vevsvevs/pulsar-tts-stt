# SPDX-License-Identifier: AGPL-3.0-only
cmake_minimum_required(VERSION 3.26)
project(pulsar_espeakbridge LANGUAGES C CXX)

find_package(Python 3.12 EXACT REQUIRED COMPONENTS Interpreter Development.SABIModule)

set(CMAKE_POSITION_INDEPENDENT_CODE ON)
add_compile_definitions(_FILE_OFFSET_BITS=64)

# Нужна только статическая библиотека: данные берём из пакета Piper и оверлея.
foreach(option IN ITEMS BUILD_SHARED_LIBS BUILD_TESTING COMPILE_INTONATIONS ENABLE_TESTS
                        USE_ASYNC USE_MBROLA USE_LIBSONIC USE_LIBPCAUDIO USE_KLATT USE_SPEECHPLAYER)
    set(${option} OFF CACHE BOOL "Не требуется для моста" FORCE)
endforeach()
set(FETCHCONTENT_FULLY_DISCONNECTED ON CACHE BOOL "Сборка без сети" FORCE)
add_subdirectory("${ESPEAK_SOURCE_DIR}" espeak EXCLUDE_FROM_ALL)

add_library(espeakbridge MODULE "${PIPER_SOURCE_DIR}/src/piper/espeakbridge.c")
set_target_properties(espeakbridge PROPERTIES PREFIX "")
target_link_libraries(espeakbridge PRIVATE espeak-ng Python::SABIModule)
