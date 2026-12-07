#pragma once

#include <common/util/utf8.h>
#include <cstdint>
#include <sstream>

namespace mock
{
    inline std::string startupError(const char* stage, const std::string& address, std::uint16_t port,
        const std::error_code& error)
    {
        std::ostringstream message;
        message << "stage=" << stage << " address=" << address << " port=" << port
                << " code=" << error.value() << " category=" << error.category().name()
                << " message=" << os::text::errorMessageUtf8(error);
        return message.str();
    }
}
