cmake_minimum_required(VERSION 3.20)

project(omniscient_c4d_bridge LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(C4D_SDK_ROOT "" CACHE PATH "Cinema 4D SDK root directory containing frameworks/")
set(C4D_SDK_INCLUDE_DIR "" CACHE PATH "Cinema 4D SDK include directory containing c4d.h (legacy override)")

set(_c4d_main_include "")
set(_c4d_core_include "")

if(C4D_SDK_ROOT)
  set(_c4d_main_include "${C4D_SDK_ROOT}/frameworks/cinema.framework/source")
  set(_c4d_core_include "${C4D_SDK_ROOT}/frameworks/core.framework/source")
else()
  set(_c4d_main_include "${C4D_SDK_INCLUDE_DIR}")
endif()

if(NOT EXISTS "${_c4d_main_include}/c4d.h")
  message(FATAL_ERROR "Set C4D_SDK_ROOT (preferred) or C4D_SDK_INCLUDE_DIR so that c4d.h can be found.")
endif()

if(NOT _c4d_core_include)
  get_filename_component(_framework_dir "${_c4d_main_include}" DIRECTORY)
  get_filename_component(_frameworks_root "${_framework_dir}" DIRECTORY)
  set(_candidate_core "${_frameworks_root}/core.framework/source")
  if(EXISTS "${_candidate_core}/maxon/apibase.h")
    set(_c4d_core_include "${_candidate_core}")
  endif()
endif()

if(NOT EXISTS "${_c4d_core_include}/maxon/apibase.h")
  message(FATAL_ERROR "Could not resolve core.framework/source (maxon/apibase.h). Set C4D_SDK_ROOT to the SDK root.")
endif()

add_library(omniscient_c4d_bridge MODULE
  # Standalone CMake path. The SDK project-definition build uses
  # omniscient_c4d_bridge/source/main.cpp instead.
  src/omniscient_c4d_bridge.cpp
)

target_include_directories(omniscient_c4d_bridge PRIVATE
  "${_c4d_main_include}"
  "${_c4d_core_include}"
  "${CMAKE_CURRENT_SOURCE_DIR}/include"
)

target_compile_definitions(omniscient_c4d_bridge PRIVATE MAXON_TARGET_RELEASE)

if(APPLE)
  target_link_options(omniscient_c4d_bridge PRIVATE "-undefined" "dynamic_lookup" "-framework" "Accelerate")
  set_target_properties(omniscient_c4d_bridge PROPERTIES SUFFIX ".xlib")
elseif(WIN32)
  target_compile_definitions(omniscient_c4d_bridge PRIVATE NOMINMAX _CRT_SECURE_NO_WARNINGS)
  set_target_properties(omniscient_c4d_bridge PROPERTIES SUFFIX ".xdl64")
else()
  set_target_properties(omniscient_c4d_bridge PROPERTIES SUFFIX ".xso64")
endif()

set_target_properties(omniscient_c4d_bridge PROPERTIES
  PREFIX ""
  OUTPUT_NAME "omniscient_c4d_bridge"
)
