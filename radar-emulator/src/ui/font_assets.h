#pragma once

#include <common/util/utf8.h>
#include <algorithm>
#include <filesystem>
#include <ostream>
#include <sstream>
#include <vector>

namespace font_assets
{
    inline std::filesystem::path executablePath(std::ostream& log)
    {
        std::vector<wchar_t> buffer(256);
        for (;;)
        {
            const DWORD length = GetModuleFileNameW(nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
            if (length == 0)
            {
                const std::error_code error(GetLastError(), std::system_category());
                log << "[error] font: executable path code=" << error.value()
                    << " category=" << error.category().name()
                    << " message=" << os::text::errorMessageUtf8(error) << '\n';
                return {};
            }
            if (length < buffer.size()) return std::filesystem::path(std::wstring(buffer.data(), length));
            if (buffer.size() >= 32768)
            {
                log << "[error] font: executable path exceeds Windows path buffer limit\n";
                return {};
            }
            buffer.resize((std::min)(buffer.size() * 2, std::size_t(32768)));
        }
    }

    inline std::filesystem::path findFontAwesome(const std::filesystem::path& executable, std::ostream& log)
    {
        if (executable.empty()) return {}; // executablePath already reported the failure.
        std::ostringstream attempts;
        for (auto directory = executable.parent_path(); !directory.empty();)
        {
            const auto path = directory / "asset" / "font" / "fa-solid-900.ttf";
            std::error_code error;
            if (std::filesystem::is_regular_file(path, error))
            {
                log << "[info] font: Font Awesome path=" << os::text::pathToUtf8(path) << '\n';
                return path;
            }
            attempts << "[error] font: Font Awesome attempted path=" << os::text::pathToUtf8(path)
                     << " code=" << error.value() << " category=" << error.category().name()
                     << " message=" << (error ? os::text::errorMessageUtf8(error) : "not a regular file") << '\n';
            const auto parent = directory.parent_path();
            if (parent == directory) break;
            directory = parent;
        }
        log << attempts.str();
        return {};
    }
}
