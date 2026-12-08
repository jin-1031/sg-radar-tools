#pragma once

#include "../../../radar-studio/src/device/retina.h"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <mutex>
#include <ostream>
#include <string>
#include <thread>
#include <vector>

class MockServer
{
public:
	struct Stats
	{
		bool running = false;
		std::string bindAddress = "0.0.0.0";
		std::uint16_t httpPort = 0;
		std::uint16_t devicePort = 0;
		int clientCount = 0;
		std::string lastError;
	};

	explicit MockServer(std::ostream& log_stream, std::string exhibitToken = {});
	~MockServer();

	bool start();
	void stop();
	void broadcastFrame(const retina::Frame& frame, std::uint64_t generation = 0, bool final = false);
	bool exhibitShutdown() const { return m_exhibitShutdown.load(); }
	bool exhibitMode() const { return !m_exhibitToken.empty(); }
	void selectExhibitRecord(std::string key, std::uint64_t revision);
	std::uint64_t exhibitPlayback() const;

	Stats getStats() const;

private:
	class ClientSession;

	void startExhibitAccept();
	void handleExhibitClient(const std::shared_ptr<retina::tcp::socket>& socket);
	std::string exhibitResponse(const std::string& method, const std::string& path);
	void cutExhibitClients();
	void checkExhibitLease();
	void startHttpAccept();
	void startDeviceAccept();
	void handleHttpClient(const std::shared_ptr<retina::tcp::socket>& socket);
	void onClientDisconnected(const std::shared_ptr<ClientSession>& session);
	void setLastError(const std::string& error);

	std::ostream& m_log;

	asio::io_context m_io;
	std::unique_ptr<asio::executor_work_guard<asio::io_context::executor_type>> m_workGuard;
	std::unique_ptr<retina::tcp::acceptor> m_httpAcceptor;
	std::unique_ptr<retina::tcp::acceptor> m_deviceAcceptor;
	std::unique_ptr<retina::tcp::acceptor> m_exhibitAcceptor;
	asio::steady_timer m_exhibitTimer{m_io};
	const std::string m_exhibitToken;
	mutable std::mutex m_exhibitMutex;
	std::string m_exhibitKey;
	std::uint64_t m_exhibitGeneration = 0;
	std::uint64_t m_selectionRevision = 0;
	std::uint64_t m_selectionEpoch = 0;
	bool m_exhibitApproved = false;
	bool m_exhibitStreaming = false;
	bool m_exhibitComplete = false;
	bool m_exhibitCutPending = false;
	std::chrono::steady_clock::time_point m_exhibitLease;

	std::vector<std::shared_ptr<ClientSession>> m_clients;
	std::atomic_int m_clientCount = 0;

	std::thread m_thread;
	std::atomic_bool m_running = false;
	std::atomic_bool m_exhibitShutdown = false;

	mutable std::mutex m_statusMutex;
	std::string m_lastError;
};
