#pragma once

#include <memory>
#include <optional>
#include <string>
#include <string_view>

namespace sunstrike {

// Single-threaded. Use a dedicated local directory. After a write failure
// the commit outcome may be unknown; destroy, reopen and load before retrying.
class Journal {
public:
    explicit Journal(const std::string& directory);
    ~Journal();
    Journal(const Journal&) = delete;
    Journal& operator=(const Journal&) = delete;

    // nullopt means no committed image. An empty image is a valid value.
    std::optional<std::string> load();
    // Broker WAL: return the base image and the ordered, verified mutations.
    std::optional<std::string> load(std::string& changes);
    // False means the caller must checkpoint the current broker instead.
    bool append_changes(std::string_view changes);
    // Cache the previous image and log just the changed middle when smaller.
    // This reduces disk writes, not CPU: broker.dump() and diffing are still
    // O(data). Checkpoints always write a complete image.
    void append(std::string_view state);
    void checkpoint(std::string_view state);

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace sunstrike
