#include "advanced_augmentation.h"

#include <algorithm>
#include <cmath>
#include <fstream>
#include <limits>
#include <stdexcept>

namespace augmentation
{
    namespace
    {
        constexpr std::size_t radarPointLimit = 5000;
        constexpr std::size_t donorPointLimit = 250000;

        double unit(std::mt19937& rng)
        {
            return (static_cast<double>(rng()) + 0.5) * 0x1p-32;
        }

        double symmetric(std::mt19937& rng, double max)
        {
            return max == 0 ? 0 : (2 * unit(rng) - 1) * max;
        }

        std::size_t pick(std::mt19937& rng, std::size_t size)
        {
            constexpr std::uint64_t domain = std::uint64_t{1} << 32;
            const auto cutoff = domain - domain % size;
            std::uint64_t draw;
            do { draw = rng(); } while (draw >= cutoff);
            return draw % size;
        }

        double separationSquared(const pcr::Point& lhs, const pcr::Point& rhs)
        {
            const auto x = double(lhs.x) - rhs.x;
            const auto y = double(lhs.y) - rhs.y;
            const auto z = double(lhs.z) - rhs.z;
            return x*x + y*y + z*z;
        }

        bool realFloat(double value)
        {
            return std::isfinite(value) && std::abs(value) <= std::numeric_limits<float>::max();
        }
    }

    void Stats::measure(double amount)
    {
        if (amount == 0)
            return;
        ++changed;
        sum += amount;
        squares += amount * amount;
        maximum = std::max(maximum, amount);
    }

    Space::Space(std::span<const double> values)
    {
        if ((values.size() != 5 && values.size() != 17) ||
            !std::all_of(values.begin(), values.end(), realFloat))
            throw std::runtime_error("invalid spatial profile values");
        range_ = values[0];
        halfHorizontalSlope_ = values[1];
        halfVerticalSlope_ = values[2];
        speedMin_ = values[3];
        speedMax_ = values[4];
        if (range_ <= 0 || range_ > 1000 || halfHorizontalSlope_ <= 0 ||
            halfVerticalSlope_ <= 0 || speedMin_ >= speedMax_)
            throw std::runtime_error("invalid spatial envelope");
        hasPose = values.size() == 17;
        if (hasPose)
        {
            std::copy(values.begin() + 5, values.end(), pose_.begin());
            for (int i = 0; i < 3; ++i)
            {
                for (int j = 0; j <= i; ++j)
                {
                    double dot = 0;
                    for (int k = 0; k < 3; ++k)
                        dot += pose_[3*i+k] * pose_[3*j+k];
                    if (std::abs(dot - (i == j ? 1.0 : 0.0)) > 1e-6)
                        throw std::runtime_error("cfg-derived rotation is not orthonormal");
                }
            }
        }
    }

    std::array<double, 3> Space::common(const pcr::Point& p) const
    {
        return {pose_[0]*p.x + pose_[1]*p.y + pose_[2]*p.z + pose_[9],
                pose_[3]*p.x + pose_[4]*p.y + pose_[5]*p.z + pose_[10],
                pose_[6]*p.x + pose_[7]*p.y + pose_[8]*p.z + pose_[11]};
    }

    bool Space::contains(const pcr::Point& p) const
    {
        const double x = p.x, y = p.y, z = p.z;
        return finitePoint(p) && y > 0 && x*x+y*y+z*z <= range_*range_
            && std::abs(x) <= y*halfHorizontalSlope_
            && std::abs(z) <= std::sqrt(x*x+y*y)*halfVerticalSlope_;
    }

    bool Space::speedAllowed(double speed) const
    {
        return std::isfinite(speed) && speed >= speedMin_ && speed <= speedMax_;
    }

    bool finitePoint(const pcr::Point& p)
    {
        return std::isfinite(p.x) && std::isfinite(p.y) && std::isfinite(p.z)
            && std::isfinite(p.doppler) && std::isfinite(p.power);
    }

    bool withinBox(const std::array<double, 3>& point, std::span<const double> values)
    {
        for (std::size_t i = 0; i < point.size(); ++i)
            if (!(values[2*i] <= point[i] && point[i] < values[2*i+1]))
                return false;
        return true;
    }

    std::vector<Donor> readDonor(const std::filesystem::path& path, const Space& space)
    {
        PointCloudRecorder recorder;
        pcr::FileHeader header{};
        std::ifstream input(path, std::ios::binary);
        if (!recorder.deserializePreservingHeader(input, header))
            throw std::runtime_error("invalid reviewed background PCR");
        std::vector<Donor> points;
        std::size_t flat = 0;
        for (auto it = recorder.sessionOrderBegin(); it != recorder.sessionOrderEnd(); ++it)
        {
            for (const auto& record : recorder.getSession(*it)->frames)
            {
                for (const auto& point : record.frame.points)
                {
                    if (space.contains(point) && space.speedAllowed(point.doppler))
                    {
                        if (points.size() >= donorPointLimit)
                            throw std::runtime_error("background exceeds eligible donor limit; select a smaller empty take");
                        points.push_back({point, flat});
                    }
                    ++flat;
                }
            }
        }
        if (points.empty())
            throw std::runtime_error("background PCR has no eligible points in the specified envelope");
        return points;
    }

    void checkStep(std::string_view kind, std::span<const double> v, const Space& space, bool hasDonor)
    {
        const bool box = kind == "space_dropout_sensor" || kind == "space_dropout_common";
        const std::size_t expected = kind == "xyz_noise" ? 3 : kind == "doppler_noise" ? 1 :
            kind == "outlier_insert" ? 9 : kind == "background_insert" ? 0 : box ? 6 : 99;
        if (expected == 99 || v.size() != expected || !std::all_of(v.begin(), v.end(), realFloat))
            throw std::runtime_error("invalid advanced step parameters");
        if ((kind == "xyz_noise" || kind == "doppler_noise") &&
                std::any_of(v.begin(), v.end(), [](double amount) { return amount < 0 || amount > 1000; }))
            throw std::runtime_error("noise bounds must be between 0 and 1000");
        if (box || kind == "outlier_insert")
            for (std::size_t i = 0; i < 6; i += 2)
                if (v[i] >= v[i+1] || std::abs(v[i]) > 1000 || std::abs(v[i+1]) > 1000)
                    throw std::runtime_error("advanced box limits are invalid");
        if (kind == "space_dropout_common" && !space.hasPose)
            throw std::runtime_error("common coordinate box requires a cfg pose");
        if (kind == "outlier_insert" && (v[6] < 0 || !space.speedAllowed(v[7]) || v[8] < 0 || v[8] > 100))
            throw std::runtime_error("invalid outlier power, doppler or spacing");
        if (kind == "background_insert" && !hasDonor)
            throw std::runtime_error("background insertion requires a reviewed donor");
    }

    void perturb(std::string_view kind, std::span<const double> v, std::uint64_t rate,
        const Space& space, std::span<const Donor> donor, std::mt19937& rng,
        pcr::Frame& frame, std::vector<Origin>& origins, int stage, Stats& stats)
    {
        if (kind == "xyz_noise" || kind == "doppler_noise")
        {
            if (std::all_of(v.begin(), v.end(), [](double amount) { return amount == 0; }))
                return;
            for (auto& point : frame.points)
            {
                ++stats.attempted;
                if (kind == "doppler_noise")
                {
                    const auto speed = point.doppler + symmetric(rng, v[0]);
                    if (!realFloat(speed) || !space.speedAllowed(static_cast<float>(speed)))
                    {
                        ++stats.rejected;
                        continue;
                    }
                    const auto rounded = static_cast<float>(speed);
                    stats.measure(std::abs(double(rounded) - point.doppler));
                    point.doppler = rounded;
                    continue;
                }
                const pcr::Point next{static_cast<float>(point.x + symmetric(rng, v[0])),
                    static_cast<float>(point.y + symmetric(rng, v[1])),
                    static_cast<float>(point.z + symmetric(rng, v[2])), point.doppler, point.power, point.targetId};
                if (!space.contains(next))
                {
                    ++stats.rejected;
                    continue;
                }
                stats.measure(std::sqrt(separationSquared(next, point)));
                point = next;
            }
            return;
        }

        const auto count = (frame.points.size() * rate + 5000) / 10000;
        if (frame.points.size() + count > radarPointLimit)
            throw std::runtime_error("insertion exceeds the ElevSafe 5000 point limit");
        for (std::size_t i = 0; i < count; ++i)
        {
            ++stats.attempted;
            if (kind == "background_insert")
            {
                const auto& sample = donor[pick(rng, donor.size())];
                auto point = sample.point;
                point.targetId = -1;
                frame.points.push_back(point);
                origins.push_back({stage, sample.index});
            }
            else
            {
                bool accepted = false;
                for (int tryIndex = 0; tryIndex < 256; ++tryIndex)
                {
                    auto gen = [&](std::size_t axis) { return static_cast<float>(v[axis] + unit(rng)*(v[axis+1]-v[axis])); };
                    pcr::Point point{gen(0), gen(2), gen(4), static_cast<float>(v[7]), static_cast<float>(v[6]), -1};
                    if (!space.contains(point) || !space.speedAllowed(point.doppler)
                            || !withinBox({point.x,point.y,point.z}, v)
                            || std::any_of(frame.points.begin(), frame.points.end(), [&](const auto& original) {
                                return separationSquared(point, original) < v[8]*v[8];
                            }))
                    {
                        ++stats.rejected;
                        continue;
                    }
                    frame.points.push_back(point);
                    origins.push_back({stage, i});
                    accepted = true;
                    break;
                }
                if (!accepted)
                    throw std::runtime_error("outlier box cannot meet the sensor/spacing constraints");
            }
            ++stats.added;
        }
    }
}
