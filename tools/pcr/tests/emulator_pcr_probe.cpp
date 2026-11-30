#include "radar-emulator/src/core/playback_controller.h"
#include "radar-emulator/src/core/point_cloud_dataset.h"
#include "radar-emulator/src/device/mock_protocol.h"

#include <iostream>

int main(int argc, char** argv)
{
    if (argc != 2)
        return 2;
    PointCloudDataset dataset;
    std::string error;
    if (!dataset.loadFromFolder(argv[1], error) || dataset.empty())
    {
        std::cerr << error << '\n';
        return 1;
    }
    for (const auto& record : dataset.getRecords())
    {
        PlaybackController playback;
        playback.setDataset(&dataset);
        playback.setLoopMode(PlaybackController::LoopMode::RestartFromBeginning);
        playback.setDefaultRecordName(record.name);
        PlaybackController::Output output;
        if (!playback.popDueFrame(output) || output.logicalFrameIndex >= record.totalFrames)
            return 1;
        const auto packet = mock::encodeRetinaPacket(output.frame);
        if (packet.empty())
            return 1;
        std::cout << record.name << " sessions=" << record.sessionCount
            << " frames=" << record.totalFrames << " first_packet=" << packet.size() << '\n';
    }
    return 0;
}
