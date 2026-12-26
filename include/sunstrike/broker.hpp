#pragma once

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

namespace sunstrike {

struct Job {
    std::uint64_t receipt;
    std::string payload;
};

// Single-threaded. Deadlines are measured against the monotonic clock.
class Broker {
public:
    using Duration = std::chrono::milliseconds;
    using Job = sunstrike::Job;

    Broker() = default;

    // Zero TTL is persistent; a negative TTL expires immediately.
    void set(std::string key, std::string value, Duration ttl = Duration::zero());
    std::optional<std::int64_t> increment(const std::string& key, std::int64_t delta = 1);
    std::optional<std::string> get(const std::string& key);
    bool del(const std::string& key);
    std::int64_t pttl(const std::string& key); // -1 persistent, -2 missing
    std::size_t size();
    std::vector<std::string> keys(const std::string& prefix);

    // Synchronous KV notifications. Observers must not throw or reenter.
    std::function<void(const std::string&, const std::string&)> on_change;

    // Logical resident bytes, including 32 bytes per key/job. Call sweep()
    // first to remove expired entries. Zero means unlimited.
    std::size_t bytes() const { return bytes_; }
    void set_limit(std::size_t bytes);

    // Restore replaces data atomically, retaining the local limit and
    // observer. No notifications during restore. Leases become ready.
    std::string dump();
    void restore(std::string_view snapshot, std::string_view changes = {});
    void track_changes() { tracking_ = true; committed_access_ = access_; }
    std::string take_changes();

    // Push IDs and lease receipts are distinct. Only a live receipt can be acked.
    std::uint64_t push(std::string queue, std::string payload,
                       Duration delay = Duration::zero(), std::string dedup = {});
    std::optional<std::uint64_t> outstanding_id(const std::string& queue, const std::string& key) const;
    std::optional<std::uint64_t> job_id(const std::string& queue, std::uint64_t receipt);
    std::optional<Job> take(const std::string& queue, Duration lease);
    bool ack(const std::string& queue, std::uint64_t receipt);
    bool renew(const std::string& queue, std::uint64_t receipt, Duration lease);
    // 0: stale receipt, 1: retry scheduled, 2: moved to dead-letter queue.
    int fail(const std::string& queue, std::uint64_t receipt, unsigned retries,
             Duration delay, const std::string& dead);
    std::size_t depth(const std::string& queue) const;
    std::vector<std::string> queues(const std::string& prefix);
    void sweep();

private:
    using Clock = std::chrono::steady_clock;
    using Time = Clock::time_point;
    static Time deadline(Time now, Duration duration);
    void expire_keys(Time now);
    void promote(Time now);
    bool tracking_ = false;
    std::string changes_;
    static std::uint64_t absolute_time(Time time);

    struct Entry {
        std::string value;
        std::optional<Time> expiry;
        std::uint64_t access;
    };
    using Entries = std::unordered_map<std::string, Entry>;
    Entries keys_;
    std::set<std::pair<Time, std::string>> expiries_;
    std::map<std::uint64_t, std::string> lru_;
    std::uint64_t access_ = 0;
    std::uint64_t committed_access_ = 0;
    std::size_t bytes_ = 0;
    std::size_t job_bytes_ = 0;
    std::size_t limit_ = 0;
    void erase(Entries::iterator it, const char* action);
    void insert(std::string key, std::string value, std::optional<Time> expiry);
    void check_capacity(std::size_t amount) const;
    void make_room(std::size_t amount);

    struct Message {
        std::uint64_t push_id;
        std::string payload;
        unsigned failures = 0;
        std::string dedup;
    };
    struct Queue {
        std::deque<Message> ready;
        std::size_t outstanding = 0;
        std::unordered_map<std::string, std::uint64_t> dedup;
    };
    struct Pending {
        std::string queue;
        Message message;
    };
    // The ID breaks deadline ties in scheduling order. For leased jobs it
    // doubles as the receipt, allowing ack to cancel the exact timer.
    using Timer = std::pair<Time, std::uint64_t>;
    std::map<Timer, Pending> pending_;
    std::unordered_map<std::uint64_t, Time> leases_;
    std::unordered_map<std::string, Queue> queues_;
    std::uint64_t next_id_ = 1;
    void schedule(std::string queue, Message message, std::optional<Time> due);
};

} // namespace sunstrike
