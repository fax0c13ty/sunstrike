#include "sunstrike/broker.hpp"

#include <algorithm>
#include <charconv>
#include <limits>
#include <stdexcept>
#include <unordered_set>

namespace sunstrike {
namespace {

constexpr auto max_bytes = std::numeric_limits<std::size_t>::max();

std::size_t charge(const std::string& name, const std::string& data) {
    constexpr std::size_t overhead = 32;
    if (name.size() > max_bytes - overhead ||
        data.size() > max_bytes - overhead - name.size()) {
        throw std::length_error("record too large");
    }
    return overhead + name.size() + data.size();
}

template<typename Map>
std::vector<std::string> names(const Map& map, const std::string& prefix) {
    std::vector<std::string> result;
    for (const auto& item : map) {
        if (item.first.starts_with(prefix)) {
            result.push_back(item.first);
        }
    }
    std::sort(result.begin(), result.end());
    return result;
}

} // namespace

Broker::Time Broker::deadline(Time now, Duration duration) {
    // Clamp before converting milliseconds to the finer clock duration.
    if (duration > std::chrono::duration_cast<Duration>(Time::max() - now)) {
        return Time::max();
    }
    return now + duration;
}

void Broker::expire_keys(Time now) {
    while (!expiries_.empty() && expiries_.begin()->first <= now) {
        erase(keys_.find(expiries_.begin()->second), "expire");
    }
}

void Broker::erase(Entries::iterator it, const char* action) {
    auto node = keys_.extract(it);
    const auto& key = node.key();
    const auto& entry = node.mapped();
    bytes_ -= charge(key, entry.value);
    if (entry.expiry) {
        expiries_.erase({*entry.expiry, key});
    }
    lru_.erase(entry.access);
    if (action && on_change) {
        on_change(key, action);
    }
}

void Broker::check_capacity(std::size_t amount) const {
    // Everything except jobs is reclaimable. Check before even sweeping.
    if (amount > (limit_ ? limit_ : max_bytes) - job_bytes_) {
        throw std::length_error("broker memory limit exceeded");
    }
}

void Broker::make_room(std::size_t amount) {
    while (bytes_ > (limit_ ? limit_ : max_bytes) - amount) {
        erase(keys_.find(lru_.begin()->second), "evict");
    }
}

void Broker::set_limit(std::size_t bytes) {
    if (bytes && bytes < job_bytes_) {
        throw std::length_error("broker memory limit below job size");
    }
    limit_ = bytes;
    expire_keys(Clock::now());
    make_room(0);
}

void Broker::insert(std::string key, std::string value, std::optional<Time> expiry) {
    bytes_ += charge(key, value);
    if (expiry) {
        expiries_.emplace(*expiry, key);
    }
    lru_.emplace(++access_, key);
    keys_.emplace(std::move(key), Entry{std::move(value), expiry, access_});
}

void Broker::set(std::string key, std::string value, Duration ttl) {
    if (ttl < Duration::zero()) {
        del(key);
        return;
    }
    const auto amount = charge(key, value);
    check_capacity(amount);
    const auto now = Clock::now();
    expire_keys(now);
    if (auto it = keys_.find(key); it != keys_.end()) {
        erase(it, nullptr);
    }
    make_room(amount);
    std::optional<Time> expiry;
    if (ttl > Duration::zero()) {
        expiry = deadline(now, ttl);
    }
    insert(std::move(key), std::move(value), expiry);
    if (on_change) {
        on_change(lru_.rbegin()->second, "set");
    }
}

std::optional<std::int64_t> Broker::increment(const std::string& key, std::int64_t delta) {
    expire_keys(Clock::now());
    auto it = keys_.find(key);
    std::int64_t value{};
    std::optional<Time> expiry;
    if (it != keys_.end()) {
        const auto& text = it->second.value;
        auto end = text.data() + text.size();
        auto [ptr, error] = std::from_chars(text.data(), end, value);
        if (error != std::errc{} || ptr != end) return std::nullopt;
        expiry = it->second.expiry;
    }
    using Bounds = std::numeric_limits<std::int64_t>;
    if ((delta > 0 && value > Bounds::max() - delta) ||
        (delta < 0 && value < Bounds::min() - delta)) return std::nullopt;
    value += delta;
    auto text = std::to_string(value);
    const auto amount = charge(key, text);
    check_capacity(amount);
    if (it != keys_.end()) erase(it, nullptr);
    make_room(amount);
    // Keep the absolute deadline: rounding PTTL on every update extends hot keys.
    insert(key, std::move(text), expiry);
    if (on_change) on_change(key, "set");
    return value;
}

std::optional<std::string> Broker::get(const std::string& key) {
    expire_keys(Clock::now());
    auto it = keys_.find(key);
    if (it == keys_.end()) {
        return std::nullopt;
    }
    auto node = lru_.extract(it->second.access);
    node.key() = it->second.access = ++access_;
    lru_.insert(lru_.end(), std::move(node));
    return it->second.value;
}

bool Broker::del(const std::string& key) {
    expire_keys(Clock::now());
    auto it = keys_.find(key);
    if (it == keys_.end()) {
        return false;
    }
    erase(it, "del");
    return true;
}

std::int64_t Broker::pttl(const std::string& key) {
    const auto now = Clock::now();
    expire_keys(now);
    auto it = keys_.find(key);
    if (it == keys_.end()) {
        return -2;
    }
    const auto expiry = it->second.expiry;
    return expiry ? std::chrono::ceil<Duration>(*expiry - now).count() : -1;
}

std::size_t Broker::size() {
    expire_keys(Clock::now());
    return keys_.size();
}

std::vector<std::string> Broker::keys(const std::string& prefix) {
    expire_keys(Clock::now());
    return names(keys_, prefix);
}

std::vector<std::string> Broker::queues(const std::string& prefix) {
    return names(queues_, prefix);
}

void Broker::promote(Time now) {
    while (!pending_.empty() && pending_.begin()->first.first <= now) {
        auto first = pending_.begin();
        auto& job = first->second;
        queues_.at(job.queue).ready.push_back(std::move(job.message));
        leases_.erase(first->first.second);
        pending_.erase(first);
    }
}

std::uint64_t Broker::push(std::string queue, std::string payload, Duration delay) {
    const auto amount = charge(queue, payload);
    check_capacity(amount);
    if (next_id_ == UINT64_MAX) {
        throw std::overflow_error("broker IDs exhausted");
    }
    const auto now = Clock::now();
    expire_keys(now);
    make_room(amount);
    promote(now); // Already-due jobs precede a new immediate push.
    const auto id = next_id_++;
    auto& state = queues_[queue];
    if (delay <= Duration::zero()) {
        state.ready.push_back({id, std::move(payload)});
    } else {
        pending_.emplace(Timer{deadline(now, delay), id},
                         Pending{std::move(queue), {id, std::move(payload)}});
    }
    ++state.outstanding;
    bytes_ += amount;
    job_bytes_ += amount;
    return id;
}

std::optional<Job> Broker::take(const std::string& queue, Duration lease) {
    if (lease <= Duration::zero()) {
        throw std::invalid_argument("lease must be positive");
    }
    const auto now = Clock::now();
    promote(now);
    auto it = queues_.find(queue);
    if (it == queues_.end() || it->second.ready.empty()) {
        return std::nullopt;
    }
    auto& ready = it->second.ready;
    if (next_id_ == UINT64_MAX) {
        throw std::overflow_error("broker IDs exhausted");
    }
    const auto receipt = next_id_++;
    const auto expiry = deadline(now, lease);
    pending_.emplace(Timer{expiry, receipt}, Pending{queue, ready.front()});
    leases_.emplace(receipt, expiry);
    Job job{receipt, std::move(ready.front().payload)};
    ready.pop_front();
    return job;
}

bool Broker::ack(const std::string& queue, std::uint64_t receipt) {
    promote(Clock::now());
    auto lease = leases_.find(receipt);
    if (lease == leases_.end()) {
        return false;
    }
    auto job = pending_.find({lease->second, receipt});
    if (job->second.queue != queue) {
        return false;
    }
    const auto amount = charge(queue, job->second.message.payload);
    bytes_ -= amount;
    job_bytes_ -= amount;
    pending_.erase(job);
    leases_.erase(lease);
    auto it = queues_.find(queue);
    if (--it->second.outstanding == 0) {
        queues_.erase(it);
    }
    return true;
}

std::size_t Broker::depth(const std::string& queue) const {
    auto it = queues_.find(queue);
    return it == queues_.end() ? 0 : it->second.outstanding;
}

void Broker::sweep() {
    const auto now = Clock::now();
    expire_keys(now);
    promote(now);
}

namespace {

// v1: magic, next ID, tagged records, FNV-1a checksum. Integers (including
// string lengths) are unsigned little-endian 64-bit. Zero expiry = persistent.
constexpr std::string_view magic = "SSBK\x01";

std::uint64_t checksum(std::string_view data) {
    std::uint64_t hash = 14695981039346656037ULL;
    for (unsigned char c : data) {
        hash = (hash ^ c) * 1099511628211ULL;
    }
    return hash;
}

void write_number(std::string& out, std::uint64_t value) {
    for (int i = 0; i < 8; ++i) {
        out.push_back(static_cast<char>(value & 255));
        value >>= 8;
    }
}

void write_string(std::string& out, const std::string& text) {
    write_number(out, text.size());
    out += text;
}

void require(bool valid) {
    if (!valid) {
        throw std::invalid_argument("invalid broker snapshot");
    }
}

struct Reader {
    std::string_view data;

    std::uint64_t number() {
        require(data.size() >= 8);
        std::uint64_t value = 0;
        for (int i = 7; i >= 0; --i) {
            value = (value << 8) | static_cast<unsigned char>(data[i]);
        }
        data.remove_prefix(8);
        return value;
    }

    std::string text() {
        const auto length = number();
        require(length <= data.size());
        std::string value(data.substr(0, length));
        data.remove_prefix(length);
        return value;
    }
};

// Use one clock pair per snapshot so equal deadlines stay equal and timers
// retain their relative order, even across a reboot.
using Nanos = std::chrono::nanoseconds;
std::uint64_t wall_time() {
    return std::chrono::duration_cast<Nanos>(
        std::chrono::system_clock::now().time_since_epoch()).count();
}

} // namespace

std::string Broker::dump() {
    const auto now = Clock::now();
    const auto wall = wall_time();
    expire_keys(now);
    promote(now);
    auto absolute = [&](Time time) {
        return wall + std::chrono::ceil<Nanos>(time - now).count();
    };
    std::string out(magic);
    write_number(out, next_id_);
    for (const auto& [access, key] : lru_) {
        const auto& entry = keys_.at(key);
        out += 'K';
        write_string(out, key);
        write_string(out, entry.value);
        write_number(out, entry.expiry ? absolute(*entry.expiry) : 0);
    }
    for (const auto& [name, queue] : queues_) {
        for (const auto& message : queue.ready) {
            out += 'R';
            write_string(out, name);
            write_string(out, message.payload);
            write_number(out, message.push_id);
        }
    }
    for (const auto& [timer, job] : pending_) {
        const bool leased = leases_.contains(timer.second);
        out += leased ? 'L' : 'D';
        write_string(out, job.queue);
        write_string(out, job.message.payload);
        write_number(out, job.message.push_id);
        write_number(out, leased ? timer.second : absolute(timer.first));
    }
    write_number(out, checksum(out));
    return out;
}

void Broker::restore(std::string_view snapshot) {
    require(snapshot.starts_with(magic) && snapshot.size() >= magic.size() + 16);
    Reader trailer{snapshot.substr(snapshot.size() - 8)};
    snapshot.remove_suffix(8);
    require(checksum(snapshot) == trailer.number());
    Reader reader{snapshot.substr(magic.size())};
    Broker loaded;
    loaded.next_id_ = reader.number();
    require(loaded.next_id_ != 0);

    const auto now = Clock::now();
    const auto wall = wall_time();
    auto relative = [&](std::uint64_t ns) {
        if (ns <= wall) {
            return now;
        }
        const auto remaining = ns - wall;
        if (remaining > static_cast<std::uint64_t>(
                std::chrono::duration_cast<Nanos>(Time::max() - now).count())) {
            return Time::max();
        }
        return now + std::chrono::ceil<Clock::duration>(Nanos(remaining));
    };

    std::unordered_set<std::uint64_t> ids;
    auto read_id = [&] {
        const auto id = reader.number();
        require(id > 0 && id < loaded.next_id_ && ids.insert(id).second);
        return id;
    };
    while (!reader.data.empty()) {
        const char tag = reader.data.front();
        reader.data.remove_prefix(1);
        auto name = reader.text();
        auto data = reader.text();
        const auto amount = charge(name, data);
        require(amount <= max_bytes - loaded.bytes_);
        if (tag == 'K') {
            require(!loaded.keys_.contains(name));
            std::optional<Time> expiry;
            if (auto ns = reader.number()) {
                expiry = relative(ns);
            }
            loaded.insert(std::move(name), std::move(data), expiry);
            continue;
        }
        require(tag == 'R' || tag == 'L' || tag == 'D');
        const auto id = read_id();
        if (tag == 'L') {
            require(read_id() > id);
        }
        auto& queue = loaded.queues_[name];
        ++queue.outstanding;
        loaded.bytes_ += amount;
        loaded.job_bytes_ += amount;
        if (tag == 'D') {
            const auto ns = reader.number();
            require(ns != 0);
            if (ns > wall) {
                loaded.pending_.emplace(Timer{relative(ns), id},
                                        Pending{std::move(name), {id, std::move(data)}});
                continue;
            }
        }
        // Ready FIFO precedes interrupted deliveries and overdue delays.
        // Append overdue timers in serialized deadline order, not ID order.
        queue.ready.push_back({id, std::move(data)});
    }
    loaded.sweep();
    loaded.set_limit(limit_);
    loaded.on_change = std::move(on_change);
    *this = std::move(loaded);
}

} // namespace sunstrike
