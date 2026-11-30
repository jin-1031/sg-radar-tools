cmake_minimum_required(VERSION 3.20)
project(PcrAugmentation LANGUAGES C CXX)

enable_testing()
set(radar_root "${CMAKE_CURRENT_SOURCE_DIR}/../..")
set(zstd_root "${radar_root}/common/thirdparty/zstd/lib")
file(GLOB zstd_sources CONFIGURE_DEPENDS
    "${zstd_root}/common/*.c" "${zstd_root}/compress/*.c" "${zstd_root}/decompress/*.c")
add_library(pcr_recorder STATIC ${zstd_sources} "${radar_root}/common/pcr/point_cloud_recorder.cpp")
target_compile_definitions(pcr_recorder PRIVATE ZSTD_DISABLE_ASM)
target_compile_features(pcr_recorder PUBLIC cxx_std_20)
target_include_directories(pcr_recorder PUBLIC "${radar_root}" "${zstd_root}")

add_library(pcr_mock_protocol STATIC "${radar_root}/radar-emulator/src/device/mock_protocol.cpp")
target_compile_features(pcr_mock_protocol PUBLIC cxx_std_20)
target_include_directories(pcr_mock_protocol PUBLIC "${radar_root}" "${radar_root}/common/thirdparty/asio/include")

add_executable(pcr_augment_core augment_core.cpp advanced_augmentation.cpp)
target_link_libraries(pcr_augment_core PRIVATE pcr_recorder pcr_mock_protocol)
if(MSVC)
    target_compile_options(pcr_augment_core PRIVATE /fp:strict)
else()
    target_compile_options(pcr_augment_core PRIVATE -ffp-contract=off)
endif()
add_executable(pcr_emulator_probe tests/emulator_pcr_probe.cpp
    "${radar_root}/radar-emulator/src/core/point_cloud_dataset.cpp"
    "${radar_root}/radar-emulator/src/core/playback_controller.cpp")
target_link_libraries(pcr_emulator_probe PRIVATE pcr_recorder pcr_mock_protocol)

add_executable(recorder_session_test "${radar_root}/radar-studio/tests/recorder_session_test.cpp")
target_link_libraries(recorder_session_test PRIVATE pcr_recorder)
add_test(NAME recorder_session_test COMMAND recorder_session_test)
