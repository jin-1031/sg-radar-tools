@echo off
setlocal EnableDelayedExpansion
rem Run from a VS2022 x64 Developer Command Prompt. Outputs stay in the ignored build tree.
for %%I in ("%~dp0..\..") do set "ROOT=%%~fI"
set "BUILD=%ROOT%\radar-emulator\x64\Release"
set "OUT=%BUILD%\tests"
if not exist "%OUT%" mkdir "%OUT%"
pushd "%OUT%"
set "ZSTD="
for %%F in ("%BUILD%\zstd*.obj" "%BUILD%\entropy_common.obj" "%BUILD%\error_private.obj" "%BUILD%\fse_compress.obj" "%BUILD%\fse_decompress.obj" "%BUILD%\hist.obj" "%BUILD%\huf_compress.obj" "%BUILD%\huf_decompress.obj" "%BUILD%\xxhash.obj" "%BUILD%\pool.obj" "%BUILD%\threading.obj") do set "ZSTD=!ZSTD! "%%~fF""
cl /nologo /EHsc /std:c++20 /O2 /MD /utf-8 /D_WIN32_WINNT=0x0601 /I"%ROOT%" /I"%ROOT%\common\thirdparty\asio\include" /I"%ROOT%\common\thirdparty\imgui" /I"%ROOT%\common\thirdparty\font-awesome" /I"%ROOT%\common\thirdparty\zstd\lib" "%~dp0font_server_test.cpp" "%ROOT%\radar-emulator\src\device\mock_server.cpp" "%ROOT%\radar-emulator\src\device\mock_protocol.cpp" "%ROOT%\radar-emulator\src\core\point_cloud_dataset.cpp" "%ROOT%\common\pcr\point_cloud_recorder.cpp" "%BUILD%\imgui.obj" "%BUILD%\imgui_draw.obj" "%BUILD%\imgui_tables.obj" "%BUILD%\imgui_widgets.obj" "%BUILD%\imgui_custom.obj" "%BUILD%\colormap.obj" !ZSTD! user32.lib ws2_32.lib /Fe:font_server_test.exe
if errorlevel 1 goto done
cl /nologo /EHsc /std:c++20 /O2 /MD /utf-8 /D_WIN32_WINNT=0x0601 /I"%ROOT%" /I"%ROOT%\common\thirdparty\asio\include" "%~dp0exhibit_gate_probe.cpp" "%BUILD%\mock_server.obj" "%BUILD%\mock_protocol.obj" "%BUILD%\point_cloud_dataset.obj" "%BUILD%\point_cloud_recorder.obj" "%BUILD%\playback_controller.obj" !ZSTD! ws2_32.lib /Fe:exhibit_gate_probe.exe
:done
set "RESULT=%errorlevel%"
popd
exit /b %RESULT%
