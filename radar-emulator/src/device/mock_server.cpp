#include "mock_server.h"

#include <algorithm>
#include <sstream>
#include <utility>

#include "mock_protocol.h"
#include "startup_error.h"

#include <algorithm>
#include <array>
#include <deque>

namespace
{
	constexpr int kServerListenBacklog = 1;

	const char* httpResponse =
		"HTTP/1.1 200 OK\r\n"
		"Content-Type: text/plain\r\n"
		"Content-Length: 2\r\n"
		"Connection: close\r\n"
		"\r\n"
		"OK";
}

class MockServer::ClientSession : public std::enable_shared_from_this<MockServer::ClientSession>
{
public:
	ClientSession(asio::io_context& io, MockServer& owner) :
		socket(io),
		m_owner(owner)
	{
	}

	void start()
	{
		doRead();
	}

	void enqueue(const std::shared_ptr<const std::vector<std::uint8_t>>& packet)
	{
		const bool was_idle = m_writeQueue.empty();
		m_writeQueue.push_back(packet);
		if (was_idle)
			doWrite();
	}

public:
	retina::tcp::socket socket;

private:
	void doRead()
	{
		auto self = shared_from_this();
		socket.async_read_some(asio::buffer(m_readBuffer), [this, self](const std::error_code& ec, std::size_t)
		{
			if (ec)
			{
				m_owner.onClientDisconnected(self);
				return;
			}

			doRead();
		});
	}

	void doWrite()
	{
		if (m_writeQueue.empty())
			return;

		auto self = shared_from_this();
		auto packet = m_writeQueue.front();
		asio::async_write(socket, asio::buffer(*packet), [this, self](const std::error_code& ec, std::size_t)
		{
			if (ec)
			{
				m_owner.onClientDisconnected(self);
				return;
			}

			m_writeQueue.pop_front();
			if (!m_writeQueue.empty())
				doWrite();
		});
	}

private:
	MockServer& m_owner;
	std::array<char, 64> m_readBuffer {};
	std::deque<std::shared_ptr<const std::vector<std::uint8_t>>> m_writeQueue;
};

MockServer::MockServer(std::ostream& log_stream, std::string exhibitToken) :
	m_log(log_stream), m_exhibitToken(std::move(exhibitToken))
{
}

MockServer::~MockServer()
{
	stop();
}

bool MockServer::start()
{
	stop();

	m_io.restart();
	m_workGuard = std::make_unique<asio::executor_work_guard<asio::io_context::executor_type>>(asio::make_work_guard(m_io));

	const retina::tcp::endpoint httpEndpoint(retina::tcp::v4(), mock::kHttpPort);
	const retina::tcp::endpoint deviceEndpoint(exhibitMode() ? asio::ip::address_v4::loopback() :
		asio::ip::address_v4::any(), mock::kDevicePort);
	const auto startError = [this](const char* stage, const retina::tcp::endpoint& endpoint, const std::error_code& error) {
		setLastError(mock::startupError(stage, endpoint.address().to_string(), endpoint.port(), error));
		stop();
		return false;
	};

	std::error_code ec;
	m_httpAcceptor = std::make_unique<retina::tcp::acceptor>(m_io);
	m_httpAcceptor->open(retina::tcp::v4(), ec);
	if (ec)
		return startError("open", httpEndpoint, ec);
	m_httpAcceptor->set_option(asio::socket_base::reuse_address(true), ec);
	m_httpAcceptor->bind(httpEndpoint, ec);
	if (ec)
		return startError("bind", httpEndpoint, ec);
	m_httpAcceptor->listen(kServerListenBacklog, ec);
	if (ec)
		return startError("listen", httpEndpoint, ec);

	m_deviceAcceptor = std::make_unique<retina::tcp::acceptor>(m_io);
	m_deviceAcceptor->open(retina::tcp::v4(), ec);
	if (ec)
		return startError("open", deviceEndpoint, ec);
	m_deviceAcceptor->set_option(asio::socket_base::reuse_address(true), ec);
	m_deviceAcceptor->bind(deviceEndpoint, ec);
	if (ec)
		return startError("bind", deviceEndpoint, ec);
	m_deviceAcceptor->listen(kServerListenBacklog, ec);
	if (ec)
		return startError("listen", deviceEndpoint, ec);

	if (exhibitMode())
	{
		m_exhibitAcceptor = std::make_unique<retina::tcp::acceptor>(m_io);
		const retina::tcp::endpoint endpoint(asio::ip::address_v4::loopback(), 19800);
		m_exhibitAcceptor->open(retina::tcp::v4(), ec);
		if (ec) return startError("open", endpoint, ec);
		m_exhibitAcceptor->bind(endpoint, ec);
		if (ec) return startError("bind", endpoint, ec);
		m_exhibitAcceptor->listen(kServerListenBacklog, ec);
		if (ec) return startError("listen", endpoint, ec);
	}
	m_running = true;
	startHttpAccept();
	startDeviceAccept();
	if (exhibitMode()) { startExhibitAccept(); checkExhibitLease(); }
	setLastError({});
	m_thread = std::thread([this]()
	{
		try
		{
			m_io.run();
		}
		catch (const std::exception& exception)
		{
			setLastError(exception.what());
		}
	});

	m_log << "[info] mock server: listening on 0.0.0.0:" << mock::kHttpPort
		<< " (HTTP), " << (exhibitMode() ? "127.0.0.1:" : "0.0.0.0:") << mock::kDevicePort << " (stream)\n";
	return true;
}

void MockServer::stop()
{
	const bool was_running = m_running.exchange(false);

	if (m_httpAcceptor || m_deviceAcceptor || !m_clients.empty())
	{
		asio::post(m_io, [this]()
		{
			std::error_code ec;
			if (m_httpAcceptor)
				m_httpAcceptor->close(ec);
			if (m_deviceAcceptor)
				m_deviceAcceptor->close(ec);

			for (const auto& client : m_clients)
			{
				if (!client)
					continue;
				client->socket.shutdown(retina::tcp::socket::shutdown_both, ec);
				client->socket.close(ec);
			}
			m_clients.clear();
			m_clientCount = 0;
		});
	}

	if (m_workGuard)
		m_workGuard.reset();

	m_io.stop();

	if (m_thread.joinable())
		m_thread.join();

	m_exhibitAcceptor.reset();
	m_httpAcceptor.reset();
	m_deviceAcceptor.reset();
	m_clients.clear();
	m_clientCount = 0;

	if (was_running)
	{
		m_log << "[info] mock server: stopped\n";
	}
}

void MockServer::broadcastFrame(const retina::Frame& frame, std::uint64_t generation, bool final)
{
	if (!m_running.load())
		return;

	auto packet = std::make_shared<const std::vector<std::uint8_t>>(mock::encodeRetinaPacket(frame));
	asio::post(m_io, [this, packet, generation, final]()
	{
		std::unique_lock lock(m_exhibitMutex, std::defer_lock);
		if (exhibitMode())
		{
			lock.lock();
			if (!generation || generation != m_exhibitGeneration || !m_exhibitApproved || m_exhibitComplete ||
				m_clients.size() != 1 || std::chrono::steady_clock::now() >= m_exhibitLease) return;
			m_exhibitStreaming = true;
		}
		for (const auto& client : m_clients)
		{
			if (client)
				client->enqueue(packet);
		}
		if (exhibitMode() && final) m_exhibitComplete = true;
	});
}

MockServer::Stats MockServer::getStats() const
{
	Stats stats;
	stats.running = m_running.load();
	if (exhibitMode()) stats.bindAddress = "127.0.0.1";
	stats.httpPort = mock::kHttpPort;
	stats.devicePort = mock::kDevicePort;
	stats.clientCount = m_clientCount.load();

	std::lock_guard<std::mutex> lock(m_statusMutex);
	stats.lastError = m_lastError;
	return stats;
}

void MockServer::startHttpAccept()
{
	if (!m_httpAcceptor)
		return;

	auto socket = std::make_shared<retina::tcp::socket>(m_io);
	m_httpAcceptor->async_accept(*socket, [this, socket](const std::error_code& ec)
	{
		if (!ec)
			handleHttpClient(socket);

		if (m_running.load())
			startHttpAccept();
	});
}

void MockServer::startDeviceAccept()
{
	if (!m_deviceAcceptor)
		return;

	auto session = std::make_shared<ClientSession>(m_io, *this);
	m_deviceAcceptor->async_accept(session->socket, [this, session](const std::error_code& ec)
	{
		if (!ec && (!exhibitMode() || m_clients.empty()))
		{
			m_clients.push_back(session);
			m_clientCount = static_cast<int>(m_clients.size());
			m_log << "[info] mock server: device client connected\n";
			session->start();
		}

		if (m_running.load())
			startDeviceAccept();
	});
}

void MockServer::handleHttpClient(const std::shared_ptr<retina::tcp::socket>& socket)
{
	auto response = std::make_shared<std::string>(httpResponse);
	asio::async_write(*socket, asio::buffer(*response), [socket, response](const std::error_code&, std::size_t)
	{
		std::error_code ec;
		socket->shutdown(retina::tcp::socket::shutdown_both, ec);
		socket->close(ec);
	});
}

void MockServer::onClientDisconnected(const std::shared_ptr<ClientSession>& session)
{
	std::error_code ec;
	session->socket.shutdown(retina::tcp::socket::shutdown_both, ec);
	session->socket.close(ec);

	if (exhibitMode() && std::find(m_clients.begin(), m_clients.end(), session) != m_clients.end())
	{
		std::lock_guard lock(m_exhibitMutex);
		if (m_exhibitApproved) ++m_exhibitGeneration;
		m_exhibitApproved = false;
		m_exhibitStreaming = false;
	}
	std::erase_if(m_clients, [&](const std::shared_ptr<ClientSession>& current)
	{
		return current == session;
	});

	m_clientCount = static_cast<int>(m_clients.size());
	m_log << "[info] mock server: device client disconnected\n";
}


void MockServer::selectExhibitRecord(std::string key, std::uint64_t revision)
{
	if (!exhibitMode()) return;
	std::uint64_t generation;
	{
		std::lock_guard lock(m_exhibitMutex);
		if (key == m_exhibitKey && revision == m_selectionRevision) return;
		m_selectionRevision = revision;
		m_exhibitKey = std::move(key);
		m_exhibitComplete = false;
		generation = ++m_exhibitGeneration;
	m_selectionEpoch = generation;
		m_exhibitApproved = false;
		m_exhibitStreaming = false;
		m_exhibitCutPending = true;
	}
	asio::post(m_io, [this, generation] {
		std::lock_guard lock(m_exhibitMutex);
		if (generation != m_exhibitGeneration) return;
		cutExhibitClients();
		m_exhibitCutPending = false;
	});
}

std::uint64_t MockServer::exhibitPlayback() const
{
	std::lock_guard lock(m_exhibitMutex);
	return !m_exhibitComplete && m_exhibitApproved && m_clientCount.load() == 1 &&
		std::chrono::steady_clock::now() < m_exhibitLease ? m_exhibitGeneration : 0;
}

void MockServer::cutExhibitClients()
{
	for (const auto& client : m_clients)
	{
		std::error_code error;
		client->socket.shutdown(retina::tcp::socket::shutdown_both, error);
		client->socket.close(error);
	}
	m_clients.clear();
	m_clientCount = 0;
}

void MockServer::startExhibitAccept()
{
	auto socket = std::make_shared<retina::tcp::socket>(m_io);
	m_exhibitAcceptor->async_accept(*socket, [this, socket](const std::error_code& error) {
		if (!error) handleExhibitClient(socket);
		if (m_running.load()) startExhibitAccept();
	});
}

void MockServer::handleExhibitClient(const std::shared_ptr<retina::tcp::socket>& socket)
{
	auto input = std::make_shared<asio::streambuf>(2048);
	auto deadline = std::make_shared<asio::steady_timer>(m_io, std::chrono::seconds(2));
	deadline->async_wait([socket](const std::error_code& error) {
		if (!error) { std::error_code ignored; socket->close(ignored); }
	});
	asio::async_read_until(*socket, *input, "\r\n\r\n",
		[this, socket, input, deadline](const std::error_code& error, std::size_t) {
			deadline->cancel();
			if (error) return;
			std::istream request(input.get());
			std::string line, method, path, version;
			std::getline(request, line);
			std::istringstream requestLine(line);
			requestLine >> method >> path >> version;
			bool authorized = false;
			while (std::getline(request, line) && line != "\r")
				if (line == "X-ElevSafe-Exhibit: " + m_exhibitToken + "\r") authorized = true;
			const std::string body = authorized ? exhibitResponse(method, path) : "";
			const auto response = std::make_shared<std::string>(std::string(body.empty() ?
				"HTTP/1.1 403 Forbidden\r\n" : "HTTP/1.1 200 OK\r\n") +
				"Content-Type: text/plain\r\nConnection: close\r\nContent-Length: " +
				std::to_string(body.size()) + "\r\n\r\n" + body);
			asio::async_write(*socket, asio::buffer(*response),
				[response, socket](const std::error_code&, std::size_t) {
					std::error_code ignored;
					socket->shutdown(retina::tcp::socket::shutdown_both, ignored);
				});
		});
}

std::string MockServer::exhibitResponse(const std::string& method, const std::string& path)
{
	std::lock_guard lock(m_exhibitMutex);
	if (method == "GET" && path == "/v1/state")
	{
		return std::to_string(m_exhibitGeneration) + "\n" + m_exhibitKey + "\n" +
			(m_exhibitCutPending ? "cutting" : m_exhibitComplete ? "completed" : m_exhibitStreaming ? "streaming" :
				m_exhibitApproved ? "approved" : "waiting") +
			"\n" + std::to_string(m_clientCount.load()) + "\n" + std::to_string(m_selectionEpoch) + "\n";
	}
	if (method == "POST" && path == "/v1/shutdown")
	{
		m_exhibitApproved = false;
		m_exhibitShutdown = true;
		cutExhibitClients();
		return "OK\n";
	}
	const std::string id = std::to_string(m_exhibitGeneration);
	const bool approve = path == "/v1/approve/" + id && !m_exhibitApproved && !m_exhibitComplete;
	const bool renew = path == "/v1/renew/" + id && m_exhibitApproved &&
		std::chrono::steady_clock::now() < m_exhibitLease;
	if (method != "POST" || (!approve && !renew) || m_exhibitKey.empty() ||
		m_exhibitCutPending || m_clientCount.load() != 1)
		return {};
	m_exhibitApproved = true;
	m_exhibitLease = std::chrono::steady_clock::now() + std::chrono::seconds(2);
	return "OK\n";
}

void MockServer::checkExhibitLease()
{
	m_exhibitTimer.expires_after(std::chrono::milliseconds(100));
	m_exhibitTimer.async_wait([this](const std::error_code& error) {
		if (error || !m_running.load()) return;
		bool expired = false;
		{
			std::lock_guard lock(m_exhibitMutex);
			if (m_exhibitApproved && std::chrono::steady_clock::now() >= m_exhibitLease)
			{
				m_exhibitApproved = false;
				m_exhibitStreaming = false;
				++m_exhibitGeneration;
				expired = true;
			}
		}
		if (expired) cutExhibitClients();
		checkExhibitLease();
	});
}

void MockServer::setLastError(const std::string& error)
{
	std::lock_guard<std::mutex> lock(m_statusMutex);
	m_lastError = error;
	if (!error.empty())
		m_log << "[error] mock server: " << error << "\n";
}
