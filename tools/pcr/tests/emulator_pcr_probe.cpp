#include "radar-emulator/src/core/playback_controller.h"
#include "radar-emulator/src/core/point_cloud_dataset.h"
#include "radar-emulator/src/device/mock_protocol.h"

#include <chrono>
#include <iostream>
#include <thread>
#include <string_view>

int main(int argc, char** argv)
{
    const bool verifyStop = argc == 3 && std::string_view(argv[2]) == "--verify-stop-at-end";
    const bool exhibit = verifyStop || (argc == 3 && std::string_view(argv[2]) == "--exhibit");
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
        const auto expectedDefault = exhibit ? PlaybackController::LoopMode::StopAtEnd : PlaybackController::LoopMode::RandomRestart;
        if (playback.getLoopMode() != expectedDefault) return 1;
        if (verifyStop) playback.setFps(240.0f);
        playback.setDefaultRecordName(record.name);
        PlaybackController::Output output;
        if (!playback.popDueFrame(output) || output.logicalFrameIndex >= record.totalFrames)
            return 1;
        if (exhibit && output.logicalFrameIndex != 0) return 1;
        const auto packet = mock::encodeRetinaPacket(output.frame);
        if (packet.empty())
            return 1;
        if (verifyStop)
        {
            for (std::size_t next = 1; next < record.totalFrames; ++next)
            {
                const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(1);
                while (!playback.popDueFrame(output))
                {
                    if (std::chrono::steady_clock::now() >= until) return 1;
                    std::this_thread::sleep_for(std::chrono::milliseconds(1));
                }
                if (output.logicalFrameIndex != next || output.streamFrameCount != next + 1) return 1;
            }
            if (!output.final) return 1;
            std::this_thread::sleep_for(std::chrono::milliseconds(15));
            if (playback.popDueFrame(output)) return 1;
            playback.reset();
            if (!playback.popDueFrame(output) || output.logicalFrameIndex != 0) return 1;
        }
        std::cout << record.name << " sessions=" << record.sessionCount
            << " frames=" << record.totalFrames << " first_packet=" << packet.size() << '\n';
    }
    return 0;
}
