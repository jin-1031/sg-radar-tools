#pragma once

#include "common/pcr/point_cloud_recorder.h"

#include <array>
#include <filesystem>
#include <random>
#include <span>
#include <string_view>

namespace augmentation
{
    struct Origin
    {
        int stage = -1; // -1: original frame point; >=0: inserting step
        std::size_t index = 0; // source point index, or donor flat index for background
    };

    struct Stats
    {
        std::size_t attempted = 0, changed = 0, rejected = 0, added = 0, removed = 0;
        double sum = 0, squares = 0, maximum = 0;
        void measure(double amount);
    };

    struct Space
    {
        explicit Space(std::span<const double> values);
        std::array<double, 3> common(const pcr::Point& point) const;
        bool contains(const pcr::Point& point) const;
        bool speedAllowed(double speed) const;
        bool hasPose = false;
    private:
        double range_, halfHorizontalSlope_, halfVerticalSlope_, speedMin_, speedMax_;
        std::array<double, 12> pose_{};
    };

    struct Donor
    {
        pcr::Point point;
        std::size_t index;
    };

    std::vector<Donor> readDonor(const std::filesystem::path& path, const Space& space);
    void checkStep(std::string_view kind, std::span<const double> values, const Space& space,
        bool hasDonor);
    bool withinBox(const std::array<double, 3>& point, std::span<const double> values);
    bool finitePoint(const pcr::Point& point);
    void perturb(std::string_view kind, std::span<const double> values, std::uint64_t basisPoints,
        const Space& space, std::span<const Donor> donor, std::mt19937& rng,
        pcr::Frame& frame, std::vector<Origin>& origins, int stage, Stats& stats);
}
