#include "../src/ui/font_assets.h"
#include "../src/device/startup_error.h"
#include "../src/device/mock_server.h"
#include "../src/core/point_cloud_dataset.h"
#include <radar-studio/src/ui/korean_font.h>
#include <common/ui/imgui_custom.h>
#include <array>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>

namespace
{
    void expect(bool ok, const char* text) { if (!ok) throw std::runtime_error(text); }

    void fonts(const std::filesystem::path& root)
    {
        const auto original = std::filesystem::current_path();
        struct Restore { std::filesystem::path path; ~Restore() { std::filesystem::current_path(path); } } restore{original};
        for (const auto& cwd : {root, root / "bin/radar-emulator", std::filesystem::temp_directory_path()})
        {
            std::filesystem::current_path(cwd);
            std::ostringstream log;
            const auto file = font_assets::findFontAwesome(font_assets::executablePath(log), log);
            expect(file == root / "asset/font/fa-solid-900.ttf", "asset path depends on CWD");
            ImGui::CreateContext();
            auto& io = ImGui::GetIO();
            io.IniFilename = nullptr;
            io.DisplaySize = ImVec2(640,480);
            io.DeltaTime = 1.0f/60.0f;
            io.BackendFlags |= ImGuiBackendFlags_RendererHasTextures;
            std::array<ImFont*,4> loaded{};
            const float sizes[] = {18,24,20,42};
            for (int i=0;i<4;++i)
            {
                loaded[i]=io.Fonts->AddFontFromFileTTF("C:/Windows/Fonts/consola.ttf",sizes[i]);
                expect(loaded[i]!=nullptr,"Consolas missing");
                expect(MyGui::mergeFont(os::text::pathToUtf8(file).c_str(),i==3?36:sizes[i]),"Font Awesome merge failed");
                expect(radar_ui::mergeKoreanFont(*io.Fonts,"C:/Windows/Fonts/malgun.ttf",sizes[i]),"Korean merge failed");
            }
            io.FontDefault=loaded[0];
            ImGui::NewFrame();
            for (auto* font:loaded)
            {
                ImGui::PushFont(font,font->LegacySize);
                auto* baked=ImGui::GetFontBaked();
                for (ImWchar cp : {ImWchar('A'),ImWchar(0xF233),ImWchar(0xF07C),ImWchar(0xF04B),ImWchar(0xF012),ImWchar(0xF058),ImWchar(0xF057),ImWchar(0xD55C),ImWchar(0xAE00)})
                {
                    const auto* glyph=baked->FindGlyphNoFallback(cp);
                    expect(glyph && glyph->Visible,"Latin/icon/Korean glyph missing");
                }
                ImGui::PopFont();
            }
            ImGui::EndFrame();
            ImGui::DestroyContext();
            std::cout<<"PASS fonts cwd="<<os::text::pathToUtf8(cwd)<<" roles=4\n";
        }
        std::ostringstream missing;
        expect(font_assets::findFontAwesome(original.root_path()/"__missing_assets__/emulator.exe",missing).empty(),"unexpected missing asset");
        expect(missing.str().find("attempted path=")!=std::string::npos && missing.str().find("message=")!=std::string::npos,"missing asset failure is silent");
    }

    void diagnostics()
    {
        const std::error_code error(10048,std::system_category());
        for(const auto* stage:{"open","bind","listen"})
        {
            const auto text=mock::startupError(stage,"0.0.0.0",8000,error);
            expect(text.find(std::string("stage=")+stage)!=std::string::npos,"wrong stage");
            expect(text.find("address=0.0.0.0 port=8000 code=10048 category=")!=std::string::npos,"missing startup fields");
            expect(text.find("message="+os::text::errorMessageUtf8(error))!=std::string::npos,"wrong UTF-8 message");
        }
        std::cout<<"PASS startup formatting open/bind/listen (synthetic errors; no socket failure claimed)\n";
    }

    void server()
    {
        std::ostringstream log;
        {
            MockServer server(log);
            if(!server.start()) throw std::runtime_error(server.getStats().lastError);
            expect(server.getStats().running,"successful server is not running");
            asio::io_context io;
            retina::tcp::socket http(io),tcp(io);
            http.connect({asio::ip::make_address("127.0.0.1"),8000});
            asio::streambuf response;
            asio::read_until(http,response,"\r\n");
            std::string line;std::istream(&response)>>line;
            expect(line=="HTTP/1.1","HTTP response missing");
            tcp.connect({asio::ip::make_address("127.0.0.1"),29172});
            std::error_code ignored;http.close(ignored);tcp.close(ignored);
            server.stop();server.stop();
            expect(!server.getStats().running,"stopped server is running");
        }
        std::cout<<"PASS normal HTTP/TCP start and repeated stop\n";

    }

    void expectBindFailure(const char* address, unsigned short port, bool exhibit)
    {
        asio::io_context io;
        const auto ip = asio::ip::make_address_v4(address);
        retina::tcp::acceptor held(io);
        held.open(retina::tcp::v4());
        BOOL exclusive = TRUE;
        expect(::setsockopt(held.native_handle(), SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
            reinterpret_cast<const char*>(&exclusive), sizeof(exclusive)) == 0,
            "exclusive conflict fixture could not be configured");
        held.bind({ip, port});
        held.listen(1);

        std::ostringstream log;
        MockServer server(log, exhibit ? std::string(64, 'a') : "");
        expect(!server.start() && !server.getStats().running, "port conflict must fail startup");
        const auto error = server.getStats().lastError;
        const auto expected = std::string("stage=bind address=") + address + " port=" + std::to_string(port);
        if (error.find(expected) == std::string::npos || error.find(" code=") == std::string::npos ||
            error.find(" category=") == std::string::npos || error.find(" message=") == std::string::npos)
            throw std::runtime_error("unexpected bind diagnosis: " + error);
        std::cout << "PASS " << error << '\n';
    }

    void conflicts()
    {
        expectBindFailure("0.0.0.0", 8000, false);
        expectBindFailure("0.0.0.0", 29172, false);
        expectBindFailure("127.0.0.1", 29172, true);
        expectBindFailure("127.0.0.1", 19800, true);
    }

    void dataset(const std::filesystem::path& root)
    {
        const auto folder = root / L"\uD55C\uAE00 \uD3F4\uB354";
        const auto file = folder / L"\uB179\uD654 1.pcr";
        expect(std::filesystem::create_directories(folder), "choose a new dataset test output");
        PointCloudRecorder recorder;
        const auto id = recorder.addSession()->id;
        recorder.appendFrame(id, {});
        {
            std::ofstream output(file, std::ios::binary);
            expect(recorder.serializeToStream(output) && output.good(), "PCR fixture write failed");
        }
        const auto name = os::text::pathToUtf8(file.filename());
        expect(os::text::pathFromUtf8(os::text::pathToUtf8(folder)) == folder, "UTF-8/native path changed");
        PointCloudDataset data;
        std::string error;
        if (!data.loadFromFolder(folder, error)) throw std::runtime_error(error);
        expect(data.getRecords().size() == 1 && data.hasRecord(name), "manual mode must preserve the UTF-8 filename");
        expect(data.getRecords().front().totalFrames == 1, "manual mode must read the PCR frame");
        if (!data.loadExhibitFolder(root, error)) throw std::runtime_error(error);
        const auto exhibitName = os::text::pathToUtf8(folder.filename()) + "/" + name;
        expect(data.getRecords().size() == 1 && data.hasRecord(exhibitName), "exhibit mode must preserve the relative UTF-8 key");
        std::cout << "PASS Korean/space PCR loading and exhibit relative key\n";
    }
}
int wmain(int argc,wchar_t** argv)
{
    try
    {
        expect(argc>=2,"choose --fonts ROOT, --diagnostics, --server, --conflicts or --dataset NEW_ROOT");
        const std::wstring mode=argv[1];
        if(mode==L"--fonts" && argc==3)fonts(std::filesystem::absolute(argv[2]));
        else if(mode==L"--diagnostics" && argc==2)diagnostics();
        else if(mode==L"--server" && argc==2)server();
        else if(mode==L"--conflicts" && argc==2)conflicts();
        else if(mode==L"--dataset" && argc==3)dataset(argv[2]);
        else throw std::runtime_error("invalid arguments");
        return 0;
    }
    catch(const std::system_error& e) { std::cerr<<"FAIL code="<<e.code().value()<<" category="<<e.code().category().name()<<" message="<<os::text::errorMessageUtf8(e.code())<<'\n'; }
    catch(const std::exception& e) { std::cerr<<"FAIL "<<e.what()<<'\n'; }
    if(ImGui::GetCurrentContext())ImGui::DestroyContext();
    return 1;
}
