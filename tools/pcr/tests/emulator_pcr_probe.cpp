#include "radar-emulator/src/core/playback_controller.h"
#include "radar-emulator/src/core/point_cloud_dataset.h"
#include "radar-emulator/src/device/mock_protocol.h"

#include <iostream>
#include <string_view>

int main(int argc, char** argv)
{
    const bool exhibit = argc == 3 && std::string_view(argv[2]) == "--exhibit";
    if (argc != 2 && !exhibit)
        return 2;
    PointCloudDataset dataset;
    std::string error;
    const bool loaded = exhibit ? dataset.loadExhibitFolder(argv[1], error) : dataset.loadFromFolder(argv[1], error);
    if (!loaded || dataset.empty())
    {
        std::cerr << error << '\n';
        return 1;
    }
    for (const auto& record : dataset.getRecords())
    {
        PlaybackController playback;
        playback.setExhibitMode(exhibit);
        playback.setDataset(&dataset);
        playback.setLoopMode(PlaybackController::LoopMode::RestartFromBeginning);
        playback.setDefaultRecordName(record.name);
        PlaybackController::Output output;
        if (!playback.popDueFrame(output) || output.logicalFrameIndex >= record.totalFrames)
            return 1;
        if (exhibit && output.logicalFrameIndex != 0) return 1;
        const auto packet = mock::encodeRetinaPacket(output.frame);
        if (packet.empty())
            return 1;
        std::cout << record.name << " sessions=" << record.sessionCount
            << " frames=" << record.totalFrames << " first_packet=" << packet.size() << '\n';
    }
    return 0;
}
