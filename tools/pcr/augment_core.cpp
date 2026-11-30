#include "advanced_augmentation.h"
#include "radar-emulator/src/device/mock_protocol.h"

#include <zstd.h>
#include <algorithm>
#include <bit>
#include <charconv>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <locale>
#include <map>
#include <numeric>
#include <optional>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string_view>
#include <tuple>

namespace
{
    using U64 = std::uint64_t;
    constexpr U64 maxTime = std::numeric_limits<std::int64_t>::max();
    constexpr U64 rateBase = 10000;
    static_assert(std::endian::native == std::endian::little && sizeof(std::size_t) == 8);

    struct Step
    {
        std::string kind;
        std::string axis;
        U64 start, end, rate, numerator, denominator;
        bool advanced = false;
        std::vector<double> values;
    };

    struct Ref
    {
        U64 frameNumber, inputTime, outputTime, pointsBefore, pointsAfter;
        std::size_t outputIndex = 0;
        bool keep = true;
        std::vector<augmentation::Origin> origins;
    };

    using EditKey = std::tuple<SessionID, std::size_t, std::size_t>;
    using Edits = std::map<EditKey, std::array<float, 3>>;

    Edits readEdits(const std::filesystem::path& path, PointCloudRecorder& recorder)
    {
        Edits edits;
        std::ifstream source(path);
        if (!source)
            throw std::runtime_error("cannot read spatial point edits");
        std::string line;
        while (std::getline(source, line))
        {
            std::istringstream record(line);
            record.imbue(std::locale::classic());
            SessionID id;
            std::size_t frame, point;
            std::array<float, 3> xyz;
            std::string extra;
            if (!(record >> id >> frame >> point >> xyz[0] >> xyz[1] >> xyz[2]) ||
                record >> extra || !std::ranges::all_of(xyz, [](float value) { return std::isfinite(value); }))
                throw std::runtime_error("invalid spatial point edit");
            const auto* session = recorder.getSession(id);
            if (!session || frame >= session->frames.size() ||
                point >= session->frames[frame].frame.points.size() ||
                !edits.emplace(EditKey{id, frame, point}, xyz).second)
                throw std::runtime_error("duplicate or out-of-range original point edit");
        }
        if (source.bad() || edits.empty())
            throw std::runtime_error("point edits are empty or unreadable");
        return edits;
    }

    std::vector<double> decimals(std::string_view text)
    {
        std::vector<double> result;
        while (!text.empty())
        {
            const auto length = text.find(',');
            const auto element = text.substr(0, length);
            double value = 0;
            const auto end = element.data() + element.size();
            const auto decoded = std::from_chars(element.data(), end, value);
            if (decoded.ec != std::errc{} || decoded.ptr != end)
                throw std::runtime_error("invalid advanced decimal argument");
            result.push_back(value);
            if (length == std::string_view::npos)
                break;
            text.remove_prefix(length + 1);
        }
        return result;
    }

    U64 number(std::string_view value)
    {
        U64 parsed = 0;
        const auto stop = value.data() + value.size();
        const auto result = std::from_chars(value.data(), stop, parsed);
        if (result.ec != std::errc{} || result.ptr != stop)
            throw std::runtime_error("invalid unsigned integer: " + std::string(value));
        return parsed;
    }

    U64 add(U64 left, U64 right, U64 limit)
    {
        if (left > limit || right > limit - left)
            throw std::runtime_error("PCR timeline or size overflow");
        return left + right;
    }

    U64 scaled(U64 time, U64 numerator, U64 denominator)
    {
        if (time / denominator > maxTime / numerator)
            throw std::runtime_error("scaled timeline overflow");
        return add(time / denominator * numerator,
            ((time % denominator) * numerator + denominator / 2) / denominator, maxTime);
    }

    std::vector<bool> dropMask(std::size_t size, U64 rate, std::mt19937& random)
    {
        const auto count = (size * rate + rateBase / 2) / rateBase;
        std::vector<bool> mask(size, count == size);
        if (count == 0 || count == size)
            return mask;

        std::vector<std::size_t> indexes(size);
        std::iota(indexes.begin(), indexes.end(), 0);
        constexpr U64 randomDomain = U64{1} << 32;
        for (std::size_t i = 0; i < count; ++i)
        {
            const auto range = size - i;
            const auto cutoff = randomDomain - randomDomain % range;
            U64 draw;
            do { draw = random(); } while (draw >= cutoff);
            std::swap(indexes[i], indexes[i + draw % range]);
            mask[indexes[i]] = true;
        }
        return mask;
    }

    void dropPoints(pcr::Frame& frame, const std::vector<bool>& removed,
        std::vector<augmentation::Origin>& origins)
    {
        std::size_t write = 0;
        for (std::size_t i = 0; i < frame.points.size(); ++i)
            if (!removed[i])
            {
                if (write != i)
                    std::memcpy(&frame.points[write], &frame.points[i], sizeof(pcr::Point));
                if (!origins.empty())
                    origins[write] = origins[i];
                ++write;
            }
        if (write != frame.points.size())
        {
            if (!origins.empty())
                origins.resize(write);
            frame.points.resize(write);
            frame.packetSize = static_cast<std::uint32_t>(mock::retinaPayloadSize(frame));
        }
    }

    void applyStep(const Step& step, PointCloudRecorder::RecordSession& session,
        std::vector<Ref>& refs, std::mt19937& random, const std::optional<augmentation::Space>& space,
        std::span<const augmentation::Donor> donor, const Edits& edits, int stage, augmentation::Stats& stats)
    {
        if (step.kind == "time_scale")
        {
            for (auto& ref : refs)
                ref.outputTime = scaled(ref.outputTime, step.numerator, step.denominator);
            return;
        }

        if (step.kind == "frame_dropout_random")
        {
            std::vector<std::size_t> interior;
            for (std::size_t i = 1; i + 1 < refs.size(); ++i)
                if (refs[i].keep)
                    interior.push_back(i);
            const auto removed = dropMask(interior.size(), step.rate, random);
            for (std::size_t i = 0; i < interior.size(); ++i)
                if (removed[i])
                    refs[interior[i]].keep = false;
            return;
        }

        const auto upper = step.axis == "index" ? refs.size() : (refs.empty() ? 0 : refs.back().inputTime + 1);
        if (step.axis != "all" && (step.start >= step.end || step.end > upper))
            throw std::runtime_error("range must be nonempty and inside the source session");
        bool matched = false;
        for (std::size_t i = 0; i < refs.size(); ++i)
        {
            auto& ref = refs[i];
            const auto coord = step.axis == "index" ? i : ref.inputTime;
            if (!ref.keep || (step.axis != "all" && (coord < step.start || coord >= step.end)))
                continue;
            matched = true;
            if (step.kind == "frame_dropout_window")
            {
                if (i != 0 && i + 1 < refs.size())
                    ref.keep = false;
            }
            else
            {
                auto& frame = session.frames[i].frame;
                if (step.kind == "geometry")
                {
                    for (std::size_t j = 0; j < ref.origins.size(); ++j)
                    {
                        const auto& origin = ref.origins[j];
                        if (origin.stage != -1)
                            continue;
                        const auto edit = edits.find({session.id, i, origin.index});
                        if (edit == edits.end())
                            continue;
                        ++stats.attempted;
                        auto& point = frame.points[j];
                        const auto& [x, y, z] = edit->second;
                        if (point.x != x || point.y != y || point.z != z)
                        {
                            point.x = x;
                            point.y = y;
                            point.z = z;
                            ++stats.changed;
                        }
                    }
                }
                else if (step.kind == "space_dropout_sensor" || step.kind == "space_dropout_common")
                {
                    std::vector<std::size_t> candidates;
                    for (std::size_t j = 0; j < frame.points.size(); ++j)
                    {
                        const auto& point = frame.points[j];
                        const auto xyz = step.kind == "space_dropout_common" ? space->common(point) :
                            std::array<double, 3>{point.x, point.y, point.z};
                        if (augmentation::withinBox(xyz, step.values))
                            candidates.push_back(j);
                    }
                    const auto selected = dropMask(candidates.size(), step.rate, random);
                    std::vector<bool> removed(frame.points.size());
                    stats.attempted += candidates.size();
                    for (std::size_t j = 0; j < selected.size(); ++j)
                        if (selected[j])
                        {
                            removed[candidates[j]] = true;
                            ++stats.removed;
                        }
                    dropPoints(frame, removed, ref.origins);
                }
                else if (step.advanced)
                {
                    const auto before = frame.points.size();
                    augmentation::perturb(step.kind, step.values, step.rate, *space, donor, random,
                        frame, ref.origins, stage, stats);
                    if (before != frame.points.size())
                        frame.packetSize = static_cast<std::uint32_t>(mock::retinaPayloadSize(frame));
                }
                else
                    dropPoints(frame, dropMask(frame.points.size(), step.rate, random), ref.origins);
            }
        }
        if (!matched && step.axis != "all")
            throw std::runtime_error("range contains no retained frame");
    }

    std::vector<Ref> transform(PointCloudRecorder::RecordSession& session,
        const std::vector<Step>& steps, std::mt19937& random, const std::optional<augmentation::Space>& space,
        std::span<const augmentation::Donor> donor, const Edits& edits, std::ostream* audit)
    {
        std::vector<Ref> refs;
        refs.reserve(session.frames.size());
        U64 time = 0;
        for (std::size_t i = 0; i < session.frames.size(); ++i)
        {
            const auto& frame = session.frames[i].frame;
            if (i)
                time = add(time, frame.deltaUs, maxTime);
            refs.push_back({frame.frameCount, time, time, frame.points.size(), frame.points.size(), i});
            if (space)
            {
                auto& origins = refs.back().origins;
                origins.reserve(frame.points.size());
                for (std::size_t j = 0; j < frame.points.size(); ++j)
                {
                    if (!augmentation::finitePoint(frame.points[j]))
                        throw std::runtime_error("non-finite source point in advanced run");
                    origins.push_back({-1, j});
                }
            }
        }
        for (const auto& bookmark : session.bookmarks)
            if (bookmark.frameIndex >= refs.size())
                throw std::runtime_error("bookmark is outside the source session");
        if (refs.empty() && !steps.empty())
            throw std::runtime_error("cannot transform an empty session");
        for (std::size_t i = 0; i < steps.size(); ++i)
        {
            augmentation::Stats stats;
            applyStep(steps[i], session, refs, random, space, donor, edits, static_cast<int>(i), stats);
            if (steps[i].kind == "geometry" && stats.attempted == 0)
                throw std::runtime_error("no reviewed point survives to the geometry step");
            if (audit && steps[i].advanced)
                *audit << "S," << session.id << ',' << i << ',' << stats.attempted << ',' << stats.changed
                       << ',' << stats.rejected << ',' << stats.added << ',' << stats.removed << ','
                       << stats.sum << ',' << stats.squares << ',' << stats.maximum << '\n';
        }

        std::size_t write = 0;
        U64 previous = 0, bytes = 0, duration = 0;
        bool changed = false;
        for (std::size_t i = 0; i < refs.size(); ++i)
        {
            auto& ref = refs[i];
            if (!ref.keep)
            {
                changed = true;
                ref.pointsAfter = 0;
                continue;
            }
            auto& record = session.frames[i];
            ref.outputIndex = write;
            ref.pointsAfter = record.frame.points.size();
            if (audit)
            {
                *audit << "P," << session.id << ',' << i << ',' << write;
                for (const auto& origin : ref.origins)
                    *audit << ',' << origin.stage << ':' << origin.index;
                *audit << '\n';
            }
            const auto gap = write ? ref.outputTime - previous : record.frame.deltaUs;
            changed |= gap != record.frame.deltaUs || ref.pointsAfter != ref.pointsBefore;
            record.frame.deltaUs = gap;
            const auto recordSize = PointCloudRecorder::frameRecordSize(record.frame);
            bytes = add(bytes, recordSize, std::numeric_limits<U64>::max());
            duration = add(duration, gap, std::numeric_limits<U64>::max());
            previous = ref.outputTime;
            if (write != i)
                session.frames[write] = std::move(record);
            ++write;
        }

        if (changed)
        {
            session.frames.resize(write);
            for (auto& record : session.frames)
                record.bytes = PointCloudRecorder::frameRecordSize(record.frame);
            session.lengthUs = duration;
            session.bytes = bytes;
            std::erase_if(session.bookmarks, [&](const auto& bookmark) { return !refs[bookmark.frameIndex].keep; });
            for (auto& bookmark : session.bookmarks)
                bookmark.frameIndex = refs[bookmark.frameIndex].outputIndex;
        }
        return refs;
    }

    int run(const std::vector<std::string>& args)
    {
        if (args.size() == 2 && args[1] == "--version")
        {
            std::cout << "pcr_augment_core/2 zstd/" << ZSTD_versionString() << '\n';
            return 0;
        }
        const bool inspect = args.size() == 3 && args[1] == "inspect";
        if (!inspect && (args.size() < 6 ||
                (args[1] != "write" && args[1] != "plan")))
            throw std::runtime_error("usage: pcr_augment_core inspect INPUT | write/plan INPUT OUTPUT SESSION|all SEED [kind axis begin end rate numerator denominator]...");
        const auto input = std::filesystem::u8path(args[2]);
        std::ifstream source(input, std::ios::binary);
        PointCloudRecorder recorder;
        pcr::FileHeader header{};
        if (!recorder.deserializePreservingHeader(source, header) || recorder.getSessionCount() == 0)
            throw std::runtime_error("invalid PCR header, lengths, compressed data or session records");
        source.close();

        std::vector<Step> steps;
        std::optional<augmentation::Space> space;
        std::filesystem::path donorPath, editPath;
        std::ofstream audit;
        U64 seed = 0;
        if (!inspect)
        {
            if (args[4] != "all")
            {
                const auto id = number(args[4]);
                if (id > UINT32_MAX || !recorder.getSession(static_cast<SessionID>(id)))
                    throw std::runtime_error("source session not found");
                std::vector<SessionID> ids(recorder.sessionOrderBegin(), recorder.sessionOrderEnd());
                for (const auto other : ids)
                    if (other != id)
                        recorder.removeSession(other);
            }
            seed = number(args[5]);
            if (seed > UINT32_MAX)
                throw std::runtime_error("seed must fit uint32");
            for (std::size_t i = 6; i < args.size(); )
            {
                if (args[i] == "--space" || args[i] == "--donor" || args[i] == "--audit" || args[i] == "--edits")
                {
                    if (i + 1 >= args.size())
                        throw std::runtime_error("advanced argument value missing");
                    if (args[i] == "--space")
                        space.emplace(decimals(args[i+1]));
                    else if (args[i] == "--donor")
                        donorPath = std::filesystem::u8path(args[i+1]);
                    else if (args[i] == "--edits")
                        editPath = std::filesystem::u8path(args[i+1]);
                    else
                    {
                        const auto auditPath = std::filesystem::u8path(args[i+1]);
                        if (std::filesystem::exists(auditPath) || std::filesystem::is_symlink(auditPath))
                            throw std::runtime_error("point audit path already exists");
                        audit.open(auditPath, std::ios::binary);
                        if (!audit)
                            throw std::runtime_error("could not open point audit");
                        audit.precision(17);
                    }
                    i += 2;
                    continue;
                }
                if (args[i] == "--op")
                {
                    if (i + 6 >= args.size())
                        throw std::runtime_error("advanced step value missing");
                    const Step step{args[i+1], args[i+2], number(args[i+3]), number(args[i+4]),
                        number(args[i+5]), 1, 1, true, decimals(args[i+6])};
                    if (step.rate > rateBase || (step.axis != "all" && step.axis != "time" && step.axis != "index"))
                        throw std::runtime_error("invalid advanced step window or rate");
                    steps.push_back(step);
                    i += 7;
                    continue;
                }
                if (i + 6 >= args.size())
                    throw std::runtime_error("basic step value missing");
                const Step step{args[i], args[i+1], number(args[i+2]), number(args[i+3]),
                    number(args[i+4]), number(args[i+5]), number(args[i+6])};
                if (step.rate > rateBase || step.numerator == 0 || step.numerator > 1000000 ||
                    step.denominator == 0 || step.denominator > 1000000 ||
                    (step.axis != "index" && step.axis != "time" && step.axis != "all") ||
                    (step.kind != "point_dropout" && step.kind != "burst_point_dropout" &&
                     step.kind != "empty_frame" && step.kind != "frame_dropout_random" &&
                     step.kind != "frame_dropout_window" && step.kind != "time_scale"))
                    throw std::runtime_error("invalid transformation");
                steps.push_back(step);
                i += 7;
            }
        }

        auto geometryCount = 0;
        for (const auto& step : steps)
            if (step.advanced)
            {
                if (!space)
                    throw std::runtime_error("missing spatial profile");
                if (step.kind == "geometry")
                {
                    if (step.axis != "all" || step.rate || !step.values.empty() || ++geometryCount != 1)
                        throw std::runtime_error("invalid or repeated geometry step");
                }
                else
                    augmentation::checkStep(step.kind, step.values, *space, !donorPath.empty());
            }
        if ((geometryCount != 0) != !editPath.empty())
            throw std::runtime_error("geometry needs a matching edit file");
        const auto edits = editPath.empty() ? Edits{} : readEdits(editPath, recorder);
        if (audit.is_open() && !space)
            throw std::runtime_error("point audit requires spatial profile");
        std::vector<augmentation::Donor> donor;
        if (!donorPath.empty())
        {
            if (!space || !std::any_of(steps.begin(), steps.end(), [](const auto& step) {
                    return step.kind == "background_insert";
                }))
                throw std::runtime_error("unexpected background donor");
            donor = augmentation::readDonor(donorPath, *space);
        }
        std::mt19937 random(static_cast<std::uint32_t>(seed));
        std::cout << "session_id,source_index,frame_count,source_us,output_index,output_us,points_before,points_after\n";
        for (auto it = recorder.sessionOrderBegin(); it != recorder.sessionOrderEnd(); ++it)
        {
            const auto id = *it;
            const auto refs = transform(*recorder.getSession(id), steps, random, space, donor, edits,
                audit.is_open() ? &audit : nullptr);
            for (std::size_t i = 0; i < refs.size(); ++i)
            {
                const auto& ref = refs[i];
                std::cout << id << ',' << i << ',' << ref.frameNumber << ',' << ref.inputTime << ',';
                if (ref.keep)
                    std::cout << ref.outputIndex << ',' << ref.outputTime;
                else
                    std::cout << ',';
                std::cout << ',' << ref.pointsBefore << ',' << ref.pointsAfter << '\n';
            }
        }

        if (audit.is_open())
        {
            audit.close();
            if (!audit)
                throw std::runtime_error("could not close point audit");
        }
        if (!inspect && args[1] == "write")
        {
            const auto output = std::filesystem::u8path(args[3]);
            if (std::filesystem::exists(output) || std::filesystem::is_symlink(output))
                throw std::runtime_error("output file already exists");
            std::ofstream stream(output, std::ios::binary);
            if (!recorder.serializePreservingHeader(stream, header))
                throw std::runtime_error("could not write PCR");
            stream.close();
            if (!stream)
                throw std::runtime_error("could not close output PCR");
        }
        return 0;
    }
}

#ifdef _WIN32
int wmain(int argc, wchar_t** argv)
#else
int main(int argc, char** argv)
#endif
{
    try
    {
        std::vector<std::string> args;
        for (int i = 0; i < argc; ++i)
        {
            const auto path = std::filesystem::path(argv[i]).u8string();
            args.emplace_back(path.begin(), path.end());
        }
        return run(args);
    }
    catch (const std::exception& error)
    {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
