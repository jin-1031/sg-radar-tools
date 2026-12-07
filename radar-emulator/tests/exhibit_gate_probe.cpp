#include "../src/device/mock_server.h"
#include "../src/core/playback_controller.h"
#include "../src/core/point_cloud_dataset.h"

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <thread>
#include <string>

// Exercise the production listener and gate without opening a GUI.
int main()
{
    const char* token = std::getenv("ELEVSAFE_EXHIBIT_TOKEN");
    MockServer server(std::cerr, token ? token : std::string(64, 'a'));
    if (!server.start()) return 1;
    std::cout << "LISTENING" << std::endl;
    std::uint64_t lastGeneration = 0;
    std::uint32_t frameNumber = 0;
    std::string selection;
    PointCloudDataset dataset;
    PlaybackController playback;
    const auto sendFrame = [&](bool final = false) {
        const auto generation = server.exhibitPlayback();
        if (!generation) return;
        if (generation != lastGeneration)
        {
            lastGeneration = generation;
            frameNumber = 0;
            playback.reset();
        }
        if (!dataset.empty())
        {
            PlaybackController::Output output;
            if (playback.popDueFrame(output))
            {
                if (!frameNumber++)
                {
                    if (const char* trace = std::getenv("ELEVSAFE_EXHIBIT_TEST_TRACE"))
                        std::ofstream(trace, std::ios::app) << output.recordName << " index=" << output.logicalFrameIndex << '\n';
                }
                server.broadcastFrame(output.frame, generation, output.final);
                if (output.final)
                    if (const char* trace = std::getenv("ELEVSAFE_EXHIBIT_TEST_TRACE"))
                        std::ofstream(std::string(trace) + ".completed", std::ios::app)
                            << output.recordName << ' ' << output.logicalFrameIndex << '\n';
            }
            return;
        }
        retina::Frame frame;
        frame.frameCount = ++frameNumber;
        server.broadcastFrame(frame, generation, final);
    };
    #ifdef _WIN32
    const auto* control = _wgetenv(L"ELEVSAFE_EXHIBIT_TEST_SELECTION");
    #else
    const auto* control = std::getenv("ELEVSAFE_EXHIBIT_TEST_SELECTION");
    #endif
    if (token && control)
    {
        if (const char* recordings = std::getenv("ELEVSAFE_EXHIBIT_TEST_REAL_PCR"))
        {
            std::string error;
            if (!dataset.loadExhibitFolder(std::filesystem::path(recordings), error))
            {
                std::cerr << error << '\n';
                return 1;
            }
            playback.setExhibitMode(true);
            playback.setDataset(&dataset);
        }
        while (!server.exhibitShutdown())
        {
            std::ifstream input{std::filesystem::path(control)};
            if (std::getline(input, selection))
            {
                std::uint64_t revision = 0;
                input >> revision;
                server.selectExhibitRecord(selection, revision);
                playback.setDefaultRecordName(selection);
            }
            sendFrame();
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }
        return 0;
    }
    std::string selected;
    std::uint64_t revision = 0;
    while (std::getline(std::cin, selection) && selection != "quit")
    {
        if (selection == "frame") sendFrame();
        else if (selection == "last") sendFrame(true);
        else if (selection == "replay") server.selectExhibitRecord(selected, ++revision);
        else { selected = selection; server.selectExhibitRecord(selected, ++revision); }
    }
}
