cmake_minimum_required(VERSION 3.16)

# Use GCC-14 for better RISC-V support if available (must be before project())
find_program(GCC14 gcc-14)
find_program(GXX14 g++-14)

if(GCC14 AND GXX14)
    set(CMAKE_C_COMPILER ${GCC14} CACHE PATH "C compiler" FORCE)
    set(CMAKE_CXX_COMPILER ${GXX14} CACHE PATH "CXX compiler" FORCE)
endif()

project(asr_cpp VERSION 3.0.0)

if(GCC14 AND GXX14)
    message(STATUS "Using GCC-14 for better RISC-V support")
else()
    message(STATUS "GCC-14 not found, using default compiler")
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Set default build type to Release if not specified
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "Choose the type of build (Debug/Release/RelWithDebInfo/MinSizeRel)" FORCE)
endif()

# Ensure Release mode has proper optimization flags
if(CMAKE_BUILD_TYPE STREQUAL "Release")
    set(CMAKE_CXX_FLAGS_RELEASE "-O3 -DNDEBUG" CACHE STRING "" FORCE)
endif()

# RISC-V specific flags for memory alignment
if(CMAKE_SYSTEM_PROCESSOR MATCHES "riscv|RISCV")
    message(STATUS "Detected RISC-V architecture, adding alignment flags")
    set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -mstrict-align -fno-aggressive-loop-optimizations")
    set(CMAKE_C_FLAGS "${CMAKE_C_FLAGS} -mstrict-align -fno-aggressive-loop-optimizations")
    add_definitions(-DFFTW_NO_SIMD)
endif()

# Find required packages
find_package(PkgConfig REQUIRED)

# Find PortAudio
pkg_check_modules(PORTAUDIO REQUIRED portaudio-2.0)

# Find libsndfile
pkg_check_modules(SNDFILE REQUIRED sndfile)

# libsamplerate (transitive dependency of audio_resampler static lib)
pkg_check_modules(SAMPLERATE QUIET samplerate)

# Find ONNX Runtime
find_path(ONNXRUNTIME_INCLUDE_DIR
    NAMES onnxruntime_cxx_api.h
    PATHS
    /usr/local/include/onnxruntime
    /usr/include/onnxruntime
    /opt/homebrew/include/onnxruntime
)

find_library(ONNXRUNTIME_LIB
    NAMES onnxruntime
    PATHS
    /usr/local/lib
    /usr/lib
    /opt/homebrew/lib
)

if(NOT ONNXRUNTIME_INCLUDE_DIR OR NOT ONNXRUNTIME_LIB)
    message(FATAL_ERROR "ONNX Runtime not found. Please install ONNX Runtime C++ library.")
endif()

# Find cURL for downloading models
find_package(CURL REQUIRED)

# Find FFTW3
if(APPLE)
    find_library(FFTW3F_LIB_PATH NAMES fftw3f PATHS /opt/homebrew/lib /usr/local/lib)
    find_path(FFTW3_INCLUDE_DIRS NAMES fftw3.h PATHS /opt/homebrew/include /usr/local/include)
    if(NOT FFTW3F_LIB_PATH OR NOT FFTW3_INCLUDE_DIRS)
        message(FATAL_ERROR "FFTW3 not found. Please install with: brew install fftw")
    endif()
    set(FFTW3_LIBRARY_DIRS /opt/homebrew/lib)
else()
    pkg_check_modules(FFTW3 REQUIRED fftw3f)
endif()

# Options
option(USE_MCP "Enable MCP (Model Context Protocol) support" ON)
option(USE_AEC "Enable WebRTC AEC (Acoustic Echo Cancellation) for barge-in support" OFF)
option(USE_AUDIO_FRONTEND "Enable WebRTC audio frontend (AGC/NS/HPF) for voice_chat" OFF)
option(USE_VP "Enable Voiceprint (speaker identification) support" ON)
option(USE_DOA "Enable DOA (Direction of Arrival) support" ON)
option(USE_KWS "Enable on-device keyword wake (components/model_zoo/kws) in voice_chat_aec" ON)

# Include directories
include_directories(${CMAKE_CURRENT_SOURCE_DIR}/include)
include_directories(${ONNXRUNTIME_INCLUDE_DIR})
include_directories(${FFTW3_INCLUDE_DIRS})

# ============================================================================
# Resolve component dependencies (SDK mode: pre-built libraries)
# ============================================================================

# audio
find_library(SPACEMIT_AUDIO_LIB NAMES spacemit_audio REQUIRED)
find_library(AUDIO_RESAMPLER_LIB NAMES audio_resampler REQUIRED)
find_path(AUDIO_INCLUDE_DIR NAMES audio_duplex.hpp REQUIRED)

# asr
find_library(ASR_LIB NAMES asr stt REQUIRED)
find_library(SENSEVOICE_LIB NAMES sensevoice REQUIRED)
find_library(ZIPFORMER_LIB NAMES zipformer REQUIRED)
find_library(KALDI_FBANK_LIB NAMES kaldi-native-fbank-core REQUIRED)
find_library(KISSFFT_FLOAT_LIB NAMES kissfft-float kissfft_float kissfft REQUIRED)
find_library(SPACEMIT_EP_LIB NAMES spacemit_ep)  # optional, K3 only
find_path(ASR_INCLUDE_DIR NAMES asr_service.h REQUIRED)

# tts (headers installed to include/tts/)
find_library(TTS_LIB NAMES tts REQUIRED)
find_library(KALDIFST_CORE_LIB NAMES kaldifst_core)
find_library(KALDIFST_FST_LIB NAMES kaldifst_fst fst)
find_path(TTS_INCLUDE_DIR NAMES tts_service.h PATH_SUFFIXES tts REQUIRED)

if(KALDIFST_CORE_LIB AND KALDIFST_FST_LIB)
    message(STATUS "kaldifst support enabled: ${KALDIFST_CORE_LIB}, ${KALDIFST_FST_LIB}")
elseif(KALDIFST_CORE_LIB OR KALDIFST_FST_LIB)
    message(FATAL_ERROR "Incomplete kaldifst libraries found. Need both kaldifst_core and kaldifst_fst/fst for libtts.a.")
else()
    message(STATUS "kaldifst libraries not found; assuming libtts.a was built with TTS_USE_FST=OFF")
endif()

# libtts.a may carry the MOSS backend, which needs sentencepiece (a static lib bundling its
# own protobuf-lite). Link it hidden so its symbols cannot interpose libonnxruntime's
# protobuf (otherwise Silero VAD fails with "Protobuf parsing failed").
find_library(SENTENCEPIECE_LIB NAMES sentencepiece)
set(TTS_EXTRA_LIBS "")
if(SENTENCEPIECE_LIB)
    message(STATUS "sentencepiece found for the libtts MOSS backend: ${SENTENCEPIECE_LIB}")
    list(APPEND TTS_EXTRA_LIBS ${SENTENCEPIECE_LIB})
    if(NOT APPLE)
        list(APPEND TTS_EXTRA_LIBS "-Wl,--exclude-libs,libsentencepiece.a")
    endif()
endif()

# vad
find_library(VAD_LIB NAMES vad REQUIRED)
find_library(SILERO_VAD_LIB NAMES silero_vad REQUIRED)
find_path(VAD_INCLUDE_DIR NAMES vad_service.h REQUIRED)

# doa
if(USE_DOA)
    find_library(DOA_LIB NAMES sound_locator REQUIRED)
    find_path(DOA_INCLUDE_DIR NAMES doa_service.h REQUIRED)
    message(STATUS "DOA support enabled")
endif()

# llm
find_library(LLM_LIB NAMES llm_service_cpp REQUIRED)
find_path(LLM_INCLUDE_DIR NAMES llm_service.h REQUIRED)

# nlohmann_json (used by daemon_config, llm_health, mcp_helper, voice_pipeline)
find_package(nlohmann_json QUIET)
if(NOT nlohmann_json_FOUND)
    find_path(NLOHMANN_JSON_INCLUDE_DIR NAMES nlohmann/json.hpp)
endif()

# mcp
if(USE_MCP)
    find_library(MCP_LIB NAMES mcp REQUIRED)
    find_path(MCP_INCLUDE_DIR NAMES mcp_service.hpp REQUIRED)
    message(STATUS "MCP support enabled")
endif()

# voiceprint
if(USE_VP)
    find_library(VOICEPRINT_LIB NAMES voiceprint REQUIRED)
    find_path(VOICEPRINT_INCLUDE_DIR NAMES vp_service.h REQUIRED)
    message(STATUS "Voiceprint support enabled")
endif()

# kws
if(USE_AEC AND USE_KWS)
    find_library(KWS_LIB NAMES kws REQUIRED)
    find_path(KWS_INCLUDE_DIR NAMES kws_service.h REQUIRED)
    message(STATUS "KWS wake support enabled")
endif()

# ============================================================================
# WebRTC Audio Processing for AEC / voice_chat audio frontend
# ============================================================================
if(USE_AEC OR USE_AUDIO_FRONTEND)
    include(${CMAKE_CURRENT_SOURCE_DIR}/cmake/webrtc_audio_processing.cmake)

    message(STATUS "WebRTC audio processing support enabled")
    message(STATUS "WebRTC library: ${WEBRTC_LIB}")
    message(STATUS "WebRTC include dirs: ${WEBRTC_INCLUDE_DIRS}")
endif()

# Copy models directory if it exists
if(EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/models)
    file(COPY ${CMAKE_CURRENT_SOURCE_DIR}/models DESTINATION ${CMAKE_BINARY_DIR})
endif()

# ============================================================================
# Common variables for both targets
# ============================================================================
set(VOICE_AGENT_COMMON_SOURCES
    src/voice_common.cpp
    src/wake_text_filter.cpp
    src/mcp_helper.cpp
    src/engine_init.cpp
    src/hid_wake_listener.cpp
    src/voice_pipeline.cpp
    src/text_buffer.cpp
    src/tool_speech.cpp
    src/speech_split.cpp
    src/llm_health.cpp
)

if(USE_DOA)
    list(APPEND VOICE_AGENT_COMMON_SOURCES src/doa_runtime.cpp)
endif()

set(VOICE_AGENT_INCLUDE_DIRS
    ${CMAKE_CURRENT_SOURCE_DIR}/include
    ${AUDIO_INCLUDE_DIR}
    ${SNDFILE_INCLUDE_DIRS}
    ${ASR_INCLUDE_DIR}
    ${TTS_INCLUDE_DIR}
    ${VAD_INCLUDE_DIR}
    ${DOA_INCLUDE_DIR}
    ${LLM_INCLUDE_DIR}
    ${ONNXRUNTIME_INCLUDE_DIR}
)

set(VOICE_AGENT_LIBS
    ${SPACEMIT_AUDIO_LIB}
    ${AUDIO_RESAMPLER_LIB}
    ${SAMPLERATE_LIBRARIES}
    ${ASR_LIB}
    ${SENSEVOICE_LIB}
    ${ZIPFORMER_LIB}
    ${KALDI_FBANK_LIB}
    ${KISSFFT_FLOAT_LIB}
    ${SPACEMIT_EP_LIB}
    ${TTS_LIB}
    ${KALDIFST_CORE_LIB}
    ${KALDIFST_FST_LIB}
    ${VAD_LIB}
    ${SILERO_VAD_LIB}
    ${DOA_LIB}
    ${LLM_LIB}
    ${ONNXRUNTIME_LIB}
    ${CURL_LIBRARIES}
    ${PORTAUDIO_LIBRARIES}
    ${SNDFILE_LIBRARIES}
    ${FFTW3_LIBRARIES}
    pthread
    m
)

set(VOICE_AGENT_LINK_DIRS
    ${PORTAUDIO_LIBRARY_DIRS}
    ${SNDFILE_LIBRARY_DIRS}
    ${FFTW3_LIBRARY_DIRS}
    ${SAMPLERATE_LIBRARY_DIRS}
)

# ============================================================================
# voice_chat_aec - Full-duplex voice chat with WebRTC AEC + barge-in
# ============================================================================
if(USE_AEC)
    add_executable(voice_chat_aec
        examples/voice_chat_aec.cpp
        src/aec_duplex_processor.cpp
        src/echo_null_beamformer.cpp
        src/voice_bus.cpp
        ${VOICE_AGENT_COMMON_SOURCES}
    )

    target_compile_definitions(voice_chat_aec PRIVATE USE_AEC)
    add_dependencies(voice_chat_aec webrtc_ap_ep)

    target_include_directories(voice_chat_aec PRIVATE
        ${VOICE_AGENT_INCLUDE_DIRS}
        ${WEBRTC_INCLUDE_DIRS}
    )

    target_link_libraries(voice_chat_aec
        ${VOICE_AGENT_LIBS}
        ${WEBRTC_LIB}
        ${TTS_EXTRA_LIBS}
    )

    target_link_directories(voice_chat_aec PRIVATE ${VOICE_AGENT_LINK_DIRS})

    if(nlohmann_json_FOUND)
        target_link_libraries(voice_chat_aec nlohmann_json::nlohmann_json)
    elseif(NLOHMANN_JSON_INCLUDE_DIR)
        target_include_directories(voice_chat_aec PRIVATE ${NLOHMANN_JSON_INCLUDE_DIR})
    endif()

    set_target_properties(voice_chat_aec PROPERTIES
        RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin
    )

    if(APPLE)
        set_target_properties(voice_chat_aec PROPERTIES
            INSTALL_RPATH "@executable_path/../lib"
            BUILD_WITH_INSTALL_RPATH TRUE
        )
    else()
        set_target_properties(voice_chat_aec PROPERTIES
            INSTALL_RPATH "$ORIGIN/../lib"
            BUILD_WITH_INSTALL_RPATH TRUE
        )
    endif()

    message(STATUS "Building voice_chat_aec with WebRTC AEC + full-duplex audio")

    if(USE_MCP)
        target_compile_definitions(voice_chat_aec PRIVATE USE_MCP)
        target_include_directories(voice_chat_aec PRIVATE ${MCP_INCLUDE_DIR})
        target_link_libraries(voice_chat_aec ${MCP_LIB})
        message(STATUS "  + MCP support enabled for voice_chat_aec")
    endif()

    if(USE_VP)
        target_compile_definitions(voice_chat_aec PRIVATE USE_VP)
        target_include_directories(voice_chat_aec PRIVATE ${VOICEPRINT_INCLUDE_DIR})
        if(APPLE)
            target_link_libraries(voice_chat_aec -Wl,-force_load,${VOICEPRINT_LIB})
        else()
            target_link_libraries(voice_chat_aec -Wl,--whole-archive ${VOICEPRINT_LIB} -Wl,--no-whole-archive)
        endif()
        message(STATUS "  + Voiceprint support enabled for voice_chat_aec")
    endif()

    if(USE_DOA)
        target_compile_definitions(voice_chat_aec PRIVATE USE_DOA)
        message(STATUS "  + DOA support enabled for voice_chat_aec")
    endif()

    if(USE_KWS)
        target_sources(voice_chat_aec PRIVATE src/kws_wake_listener.cpp)
        target_compile_definitions(voice_chat_aec PRIVATE USE_KWS)
        target_include_directories(voice_chat_aec PRIVATE ${KWS_INCLUDE_DIR})
        target_link_libraries(voice_chat_aec ${KWS_LIB})
        message(STATUS "  + KWS wake support enabled for voice_chat_aec")
    endif()

    install(TARGETS voice_chat_aec RUNTIME DESTINATION bin)

    # aec_echo_capture: play WAVs through the same AEC duplex path and dump aligned tracks
    add_executable(aec_echo_capture
        examples/aec_echo_capture.cpp
        src/aec_duplex_processor.cpp
        src/echo_null_beamformer.cpp
        src/voice_common.cpp
    )
    target_compile_definitions(aec_echo_capture PRIVATE USE_AEC)
    add_dependencies(aec_echo_capture webrtc_ap_ep)
    target_include_directories(aec_echo_capture PRIVATE
        ${VOICE_AGENT_INCLUDE_DIRS}
        ${WEBRTC_INCLUDE_DIRS}
    )
    target_link_libraries(aec_echo_capture
        ${SPACEMIT_AUDIO_LIB}
        ${AUDIO_RESAMPLER_LIB}
        ${SAMPLERATE_LIBRARIES}
        ${PORTAUDIO_LIBRARIES}
        ${SNDFILE_LIBRARIES}
        ${WEBRTC_LIB}
        pthread
        m
    )
    target_link_directories(aec_echo_capture PRIVATE ${VOICE_AGENT_LINK_DIRS})
    set_target_properties(aec_echo_capture PROPERTIES
        RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin
        INSTALL_RPATH "$ORIGIN/../lib"
        BUILD_WITH_INSTALL_RPATH TRUE
    )
    install(TARGETS aec_echo_capture RUNTIME DESTINATION bin)

    # echo_null_replay: run the KWS-path loudspeaker null offline on aec_dump_raw/ref.wav
    add_executable(echo_null_replay
        examples/echo_null_replay.cpp
        src/echo_null_beamformer.cpp
    )
    target_include_directories(echo_null_replay PRIVATE ${VOICE_AGENT_INCLUDE_DIRS})
    target_link_libraries(echo_null_replay ${SNDFILE_LIBRARIES} m)
    target_link_directories(echo_null_replay PRIVATE ${VOICE_AGENT_LINK_DIRS})
    set_target_properties(echo_null_replay PROPERTIES
        RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin
        INSTALL_RPATH "$ORIGIN/../lib"
        BUILD_WITH_INSTALL_RPATH TRUE
    )
    install(TARGETS echo_null_replay RUNTIME DESTINATION bin)
endif()

# ============================================================================
# voice_chat - Voice chat without AEC (for hardware with built-in AEC)
# ============================================================================
set(VOICE_CHAT_SOURCES
    examples/voice_chat.cpp
    ${VOICE_AGENT_COMMON_SOURCES}
)

if(USE_AUDIO_FRONTEND)
    list(APPEND VOICE_CHAT_SOURCES src/webrtc_audio_frontend.cpp)
endif()

add_executable(voice_chat ${VOICE_CHAT_SOURCES})

target_include_directories(voice_chat PRIVATE ${VOICE_AGENT_INCLUDE_DIRS})

target_link_libraries(voice_chat ${VOICE_AGENT_LIBS} ${TTS_EXTRA_LIBS})

target_link_directories(voice_chat PRIVATE ${VOICE_AGENT_LINK_DIRS})

if(nlohmann_json_FOUND)
    target_link_libraries(voice_chat nlohmann_json::nlohmann_json)
elseif(NLOHMANN_JSON_INCLUDE_DIR)
    target_include_directories(voice_chat PRIVATE ${NLOHMANN_JSON_INCLUDE_DIR})
endif()

set_target_properties(voice_chat PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin
)

if(APPLE)
    set_target_properties(voice_chat PROPERTIES
        INSTALL_RPATH "@executable_path/../lib"
        BUILD_WITH_INSTALL_RPATH TRUE
    )
else()
    set_target_properties(voice_chat PROPERTIES
        INSTALL_RPATH "$ORIGIN/../lib"
        BUILD_WITH_INSTALL_RPATH TRUE
    )
endif()

message(STATUS "Building voice_chat (no AEC, independent capture/playback)")

if(USE_MCP)
    target_compile_definitions(voice_chat PRIVATE USE_MCP)
    target_include_directories(voice_chat PRIVATE ${MCP_INCLUDE_DIR})
    target_link_libraries(voice_chat ${MCP_LIB})
    message(STATUS "  + MCP support enabled for voice_chat")
endif()

if(USE_VP)
    target_compile_definitions(voice_chat PRIVATE USE_VP)
    target_include_directories(voice_chat PRIVATE ${VOICEPRINT_INCLUDE_DIR})
    if(APPLE)
        target_link_libraries(voice_chat -Wl,-force_load,${VOICEPRINT_LIB})
    else()
        target_link_libraries(voice_chat -Wl,--whole-archive ${VOICEPRINT_LIB} -Wl,--no-whole-archive)
    endif()
    message(STATUS "  + Voiceprint support enabled for voice_chat")
endif()

if(USE_DOA)
    target_compile_definitions(voice_chat PRIVATE USE_DOA)
    message(STATUS "  + DOA support enabled for voice_chat")
endif()

if(USE_AUDIO_FRONTEND)
    add_dependencies(voice_chat webrtc_ap_ep)
    target_compile_definitions(voice_chat PRIVATE USE_AUDIO_FRONTEND)
    target_include_directories(voice_chat PRIVATE ${WEBRTC_INCLUDE_DIRS})
    target_link_libraries(voice_chat ${WEBRTC_LIB})
    message(STATUS "  + WebRTC audio frontend enabled for voice_chat")
endif()

install(TARGETS voice_chat RUNTIME DESTINATION bin)

if(USE_AEC OR USE_AUDIO_FRONTEND)
    get_filename_component(_WEBRTC_LIB_DIR "${WEBRTC_LIB}" DIRECTORY)
    install(FILES "${_WEBRTC_LIB_DIR}/libwebrtc-audio-processing-2.so.1" DESTINATION lib)
    install(CODE "execute_process(COMMAND ${CMAKE_COMMAND} -E create_symlink
        libwebrtc-audio-processing-2.so.1
        \$ENV{DESTDIR}\${CMAKE_INSTALL_PREFIX}/lib/libwebrtc-audio-processing-2.so)")
endif()

# ============================================================================
# text_chat - stdin text instead of mic/ASR, timed fake playback, wav per turn
# ptt_chat  - push-to-talk: recorded wav from stdin commands -> ASR -> speaker
# ============================================================================
foreach(_chat text_chat ptt_chat)
    add_executable(${_chat} examples/${_chat}.cpp ${VOICE_AGENT_COMMON_SOURCES})
    target_include_directories(${_chat} PRIVATE ${VOICE_AGENT_INCLUDE_DIRS})
    target_link_libraries(${_chat} ${VOICE_AGENT_LIBS} ${TTS_EXTRA_LIBS})
    target_link_directories(${_chat} PRIVATE ${VOICE_AGENT_LINK_DIRS})
    if(nlohmann_json_FOUND)
        target_link_libraries(${_chat} nlohmann_json::nlohmann_json)
    elseif(NLOHMANN_JSON_INCLUDE_DIR)
        target_include_directories(${_chat} PRIVATE ${NLOHMANN_JSON_INCLUDE_DIR})
    endif()
    set_target_properties(${_chat} PROPERTIES RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)
    if(APPLE)
        set_target_properties(${_chat} PROPERTIES
            INSTALL_RPATH "@executable_path/../lib"
            BUILD_WITH_INSTALL_RPATH TRUE
        )
    else()
        set_target_properties(${_chat} PROPERTIES
            INSTALL_RPATH "$ORIGIN/../lib"
            BUILD_WITH_INSTALL_RPATH TRUE
        )
    endif()
    if(USE_MCP)
        target_compile_definitions(${_chat} PRIVATE USE_MCP)
        target_include_directories(${_chat} PRIVATE ${MCP_INCLUDE_DIR})
        target_link_libraries(${_chat} ${MCP_LIB})
    endif()
    if(USE_DOA)
        target_compile_definitions(${_chat} PRIVATE USE_DOA)
    endif()
    install(TARGETS ${_chat} RUNTIME DESTINATION bin)
endforeach()
message(STATUS "Building text_chat (text input, fake playback) and ptt_chat (push-to-talk)")

# ============================================================================
# voice_chat_daemon - "傻瓜化" launcher (manages llama-server + voice_chat)
# ============================================================================
add_executable(voice_chat_daemon
    examples/voice_chat_daemon.cpp
    src/daemon_config.cpp
    src/wake_text_filter.cpp
)

target_include_directories(voice_chat_daemon PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/src
    ${CMAKE_CURRENT_SOURCE_DIR}/include
    ${AUDIO_INCLUDE_DIR}
    ${CURL_INCLUDE_DIRS}
    ${PORTAUDIO_INCLUDE_DIRS}
)

target_link_libraries(voice_chat_daemon
    ${SPACEMIT_AUDIO_LIB}
    ${CURL_LIBRARIES}
    ${PORTAUDIO_LIBRARIES}
    pthread
)

target_link_directories(voice_chat_daemon PRIVATE
    ${PORTAUDIO_LIBRARY_DIRS}
)

if(nlohmann_json_FOUND)
    target_link_libraries(voice_chat_daemon nlohmann_json::nlohmann_json)
elseif(NLOHMANN_JSON_INCLUDE_DIR)
    target_include_directories(voice_chat_daemon PRIVATE ${NLOHMANN_JSON_INCLUDE_DIR})
else()
    find_path(NLOHMANN_JSON_INCLUDE_DIR NAMES nlohmann/json.hpp REQUIRED)
    target_include_directories(voice_chat_daemon PRIVATE ${NLOHMANN_JSON_INCLUDE_DIR})
endif()

set_target_properties(voice_chat_daemon PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin
)

if(APPLE)
    set_target_properties(voice_chat_daemon PROPERTIES
        INSTALL_RPATH "@executable_path/../lib"
        BUILD_WITH_INSTALL_RPATH TRUE
    )
else()
    set_target_properties(voice_chat_daemon PROPERTIES
        INSTALL_RPATH "$ORIGIN/../lib"
        BUILD_WITH_INSTALL_RPATH TRUE
    )
endif()

message(STATUS "Building voice_chat_daemon (lightweight launcher)")

install(TARGETS voice_chat_daemon RUNTIME DESTINATION bin)
install(FILES tools/info_mcp/info_mcp.py DESTINATION share/omni_agent)
