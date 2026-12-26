#include "sunstrike/broker.hpp"

#include <algorithm>
#include <charconv>
#include <limits>
#include <stdexcept>
#include <unordered_set>

namespace sunstrike {
namespace {

constexpr auto max_bytes = std::numeric_limits<std::size_t>::max();
void write_number(std::string& out, std::uint64_t value);
void write_string(std::string& out, const std::string& text);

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
    if (tracking_ && action && std::string_view(action) != "expire") {
        changes_ += 'X';
        write_string(changes_, key);
    }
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
    if (tracking_) {
        changes_ += 'K';
        write_string(changes_, key);
        write_string(changes_, value);
        write_number(changes_, expiry ? absolute_time(*expiry) : 0);
    }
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
        if (tracking_) {
            changes_ += 'P';
            write_number(changes_, first->first.second);
        }
        auto& job = first->second;
        queues_.at(job.queue).ready.push_back(std::move(job.message));
        leases_.erase(first->first.second);
        pending_.erase(first);
    }
}

std::optional<std::uint64_t> Broker::outstanding_id(const std::string& queue, const std::string& key) const {
    auto q = queues_.find(queue);
    if (q == queues_.end()) return {};
    auto it = q->second.dedup.find(key);
    if (it == q->second.dedup.end()) return {};
    return it->second;
}

std::optional<std::uint64_t> Broker::job_id(const std::string& queue, std::uint64_t receipt) {
    promote(Clock::now());
    auto lease = leases_.find(receipt);
    if (lease == leases_.end()) return {};
    const auto& job = pending_.at({lease->second, receipt});
    if (job.queue != queue) return {};
    return job.message.push_id;
}

std::uint64_t Broker::push(std::string queue, std::string payload, Duration delay, std::string dedup) {
    if (!dedup.empty()) {
        if (auto id = outstanding_id(queue, dedup)) return *id;
    }
    const auto amount = charge(queue, payload) + dedup.size();
    check_capacity(amount);
    if (next_id_ == UINT64_MAX) {
        throw std::overflow_error("broker IDs exhausted");
    }
    const auto now = Clock::now();
    expire_keys(now);
    make_room(amount);
    promote(now); // Already-due jobs precede a new immediate push.
    const auto id = next_id_++;
    schedule(std::move(queue), {id, std::move(payload), 0, std::move(dedup)},
             delay > Duration::zero() ? std::optional(deadline(now, delay)) : std::nullopt);
    return id;
}

void Broker::schedule(std::string queue, Message message, std::optional<Time> due) {
    const auto amount = charge(queue, message.payload) + message.dedup.size();
    if (tracking_) {
        changes_ += due ? 'D' : 'R';
        write_string(changes_, queue);
        write_string(changes_, message.payload);
        write_number(changes_, message.push_id);
        write_number(changes_, message.failures);
        write_string(changes_, message.dedup);
        if (due) write_number(changes_, absolute_time(*due));
    }
    auto& state = queues_[queue];
    if (!message.dedup.empty()) state.dedup.emplace(message.dedup, message.push_id);
    ++state.outstanding;
    bytes_ += amount;
    job_bytes_ += amount;
    if (due) {
        const auto id = message.push_id;
        pending_.emplace(Timer{*due, id}, Pending{std::move(queue), std::move(message)});
    } else {
        state.ready.push_back(std::move(message));
    }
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
    if (tracking_) {
        changes_ += 'T';
        write_string(changes_, queue);
        write_number(changes_, ready.front().push_id);
        write_number(changes_, receipt);
        write_number(changes_, absolute_time(expiry));
    }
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
    if (tracking_) {
        changes_ += 'A';
        write_number(changes_, receipt);
    }
    auto it = queues_.find(queue);
    const auto& message = job->second.message;
    const auto amount = charge(queue, message.payload) + message.dedup.size();
    if (!message.dedup.empty()) it->second.dedup.erase(message.dedup);
    bytes_ -= amount;
    job_bytes_ -= amount;
    pending_.erase(job);
    leases_.erase(lease);
    if (--it->second.outstanding == 0) {
        queues_.erase(it);
    }
    return true;
}

bool Broker::renew(const std::string& queue, std::uint64_t receipt, Duration lease) {
    if (lease <= Duration::zero()) throw std::invalid_argument("lease must be positive");
    const auto now = Clock::now();
    promote(now);
    auto it = leases_.find(receipt);
    if (it == leases_.end()) return false;
    auto job = pending_.find({it->second, receipt});
    if (job->second.queue != queue) return false;
    auto node = pending_.extract(job);
    node.key().first = it->second = deadline(now, lease);
    pending_.insert(std::move(node));
    if (tracking_) {
        changes_ += 'U';
        write_number(changes_, receipt);
        write_number(changes_, absolute_time(it->second));
    }
    return true;
}

int Broker::fail(const std::string& queue, std::uint64_t receipt, unsigned retries,
                 Duration delay, const std::string& dead) {
    if (queue == dead || dead.empty() || delay <= Duration::zero())
        throw std::invalid_argument("expected positive retry delay and separate dead-letter queue");
    const auto now = Clock::now();
    promote(now);
    auto it = leases_.find(receipt);
    if (it == leases_.end()) return 0;
    auto job = pending_.find({it->second, receipt});
    if (job->second.queue != queue) return 0;
    auto message = job->second.message;
    const bool exhausted = message.failures >= retries;
    const auto& target = exhausted ? dead : queue;
    const auto previous = queue.size() + message.dedup.size();
    const auto extra = target.size() > previous ? target.size() - previous : 0;
    check_capacity(extra);
    std::optional<Time> due;
    if (!exhausted) {
        constexpr auto maximum = std::chrono::duration_cast<Duration>(std::chrono::hours(365 * 24));
        delay = std::min(delay, maximum);
        for (unsigned n = 0; n < message.failures && delay < maximum; ++n)
            delay = std::min(delay * 2, maximum);
        due = deadline(now, delay);
        ++message.failures;
    } else {
        message.failures = 0;
        message.dedup.clear();
    }
    // Remove and requeue in the same command and the same WAL frame.
    if (!ack(queue, receipt)) return 0;
    make_room(charge(target, message.payload) + message.dedup.size());
    schedule(target, std::move(message), due);
    return exhausted ? 2 : 1;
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

// v2 adds job failure counts and lease deadlines for WAL replay. Integers (including
// string lengths) are unsigned little-endian 64-bit. Zero expiry = persistent.
constexpr std::string_view legacy_magic = "SSBK\x01";
constexpr std::string_view magic = "SSBK\x02";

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

std::uint64_t Broker::absolute_time(Time time) {
    return wall_time() + std::chrono::ceil<Nanos>(time - Clock::now()).count();
}

std::string Broker::take_changes() {
    // Fold reads into the next commit in LRU order, at most once per live key.
    if (access_ != committed_access_) {
        for (auto it = lru_.upper_bound(committed_access_); it != lru_.end(); ++it) {
            changes_ += 'G';
            write_string(changes_, it->second);
        }
        committed_access_ = access_;
    }
    return std::exchange(changes_, {});
}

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
            write_number(out, message.failures);
            write_string(out, message.dedup);
        }
    }
    for (const auto& [timer, job] : pending_) {
        const bool leased = leases_.contains(timer.second);
        out += leased ? 'L' : 'D';
        write_string(out, job.queue);
        write_string(out, job.message.payload);
        write_number(out, job.message.push_id);
        write_number(out, job.message.failures);
        write_string(out, job.message.dedup);
        if (leased) write_number(out, timer.second);
        write_number(out, absolute(timer.first));
    }
    write_number(out, checksum(out));
    return out;
}

void Broker::restore(std::string_view snapshot, std::string_view changes) {
    const bool legacy = snapshot.starts_with(legacy_magic);
    require((legacy || snapshot.starts_with(magic)) && snapshot.size() >= magic.size() + 16);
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

    // Do not redeliver leases or promote timers until all later ACKs and
    // recorded promotions have replayed. Index timers by receipt or push ID.
    struct Timed { std::uint64_t due; Pending job; };
    std::unordered_map<std::uint64_t, Timed> timers;
    std::unordered_set<std::uint64_t> ids;
    bool wal = false;
    auto read_id = [&] {
        const auto id = reader.number();
        if (wal && id == loaded.next_id_ && id < UINT64_MAX) ++loaded.next_id_;
        require(id > 0 && id < loaded.next_id_ && ids.insert(id).second);
        return id;
    };
    while (!reader.data.empty() || !changes.empty()) {
        if (reader.data.empty()) {
            reader.data = std::exchange(changes, {});
            wal = true;
        }
        const char tag = reader.data.front();
        reader.data.remove_prefix(1);
        if (wal && (tag == 'A' || tag == 'P' || tag == 'U')) {
            const auto token = reader.number();
            auto it = timers.find(token);
            require(it != timers.end());
            auto& job = it->second.job;
            if (tag == 'U') {
                require(token != job.message.push_id);
                it->second.due = reader.number();
                continue;
            }
            if (tag == 'P') {
                loaded.queues_.at(job.queue).ready.push_back(std::move(job.message));
            } else {
                require(token != job.message.push_id);
                auto q = loaded.queues_.find(job.queue);
                q->second.dedup.erase(job.message.dedup);
                if (--q->second.outstanding == 0) loaded.queues_.erase(q);
                auto amount = charge(job.queue, job.message.payload) + job.message.dedup.size();
                loaded.bytes_ -= amount;
                loaded.job_bytes_ -= amount;
                ids.erase(job.message.push_id);
            }
            timers.erase(it);
            continue;
        }
        auto name = reader.text();
        if (wal && tag == 'G') {
            auto& entry = loaded.keys_.at(name);
            loaded.lru_.erase(entry.access);
            entry.access = ++loaded.access_;
            loaded.lru_.emplace(entry.access, name);
            continue;
        }
        if (wal && tag == 'T') {
            auto& ready = loaded.queues_.at(name).ready;
            require(!ready.empty() && ready.front().push_id == reader.number());
            const auto receipt = reader.number();
            require(receipt == loaded.next_id_ && receipt < UINT64_MAX);
            ++loaded.next_id_;
            timers.emplace(receipt, Timed{reader.number(), {name, std::move(ready.front())}});
            ready.pop_front();
            continue;
        }
        if (wal && (tag == 'X' || tag == 'K')) {
            auto it = loaded.keys_.find(name);
            if (it != loaded.keys_.end()) loaded.erase(it, nullptr);
            if (tag == 'X') continue;
        }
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
        require(tag == 'R' || (!wal && tag == 'L') || tag == 'D');
        const auto id = read_id();
        const auto failures = legacy && !wal ? 0 : reader.number();
        require(failures <= std::numeric_limits<unsigned>::max());
        Message message{id, std::move(data), static_cast<unsigned>(failures),
                        legacy && !wal ? std::string{} : reader.text()};
        auto token = id;
        if (tag == 'L') {
            token = read_id();
            require(token > id);
        }
        auto& queue = loaded.queues_[name];
        if (!message.dedup.empty()) require(queue.dedup.emplace(message.dedup, id).second);
        require(message.dedup.size() <= max_bytes - loaded.bytes_ - amount);
        ++queue.outstanding;
        loaded.bytes_ += amount + message.dedup.size();
        loaded.job_bytes_ += amount + message.dedup.size();
        if (tag == 'D' || (tag == 'L' && !legacy)) {
            const auto ns = reader.number();
            require(ns != 0);
            if (!legacy || wal || ns > wall) {
                timers.emplace(token, Timed{ns, {std::move(name), std::move(message)}});
                continue;
            }
        }
        queue.ready.push_back(std::move(message));
    }
    std::map<std::pair<std::uint64_t, std::uint64_t>, Pending> recovered;
    for (auto& [token, timer] : timers) {
        if (timer.job.message.push_id == token && timer.due > wall) {
            loaded.pending_.emplace(Timer{relative(timer.due), token}, std::move(timer.job));
        } else {
            recovered.emplace(std::pair{timer.due, token}, std::move(timer.job));
        }
    }
    for (auto& [_, job] : recovered)
        loaded.queues_.at(job.queue).ready.push_back(std::move(job.message));
    loaded.sweep();
    loaded.set_limit(limit_);
    loaded.on_change = std::move(on_change);
    loaded.tracking_ = tracking_;
    *this = std::move(loaded);
}

} // namespace sunstrike
