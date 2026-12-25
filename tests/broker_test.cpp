#include "sunstrike/broker.hpp"

#include <iostream>
#include <stdexcept>
#include <thread>
#include <vector>

using namespace std::chrono_literals;
using sunstrike::Broker;

namespace {

void check(bool condition, const char* message) {
    if (!condition) {
        throw std::runtime_error(message);
    }
}

void keys() {
    Broker b;
    check(!b.get("k") && b.pttl("k") == -2 && !b.del("k"), "missing key");
    b.set("k", "", 1h);
    auto ttl = b.pttl("k");
    check(b.get("k") == "" && ttl > 0 && ttl <= 3600000, "empty value with TTL");
    b.set("k", "old", 20ms);
    b.set("k", "new");
    b.set("gone", "value", 20ms);
    b.set("deleted", "value", 20ms);
    check(b.del("deleted"), "delete expiring key");
    b.set("deleted", "replacement", Broker::Duration::max());
    std::this_thread::sleep_for(30ms);
    check(b.size() == 2 && !b.get("gone") && b.pttl("gone") == -2, "lazy expiry");
    check(b.get("k") == "new" && b.pttl("k") == -1, "overwrite clears TTL");
    check(b.get("deleted") == "replacement", "old timer cancelled");
    check(b.del("k") && !b.del("k"), "delete exactly once");
}

void fifo() {
    Broker b;
    check(!b.take("q", 1h) && b.depth("q") == 0, "empty queue");
    auto id = b.push("q", "first");
    check(b.push("q", "second") != id, "unique push IDs");
    b.push("other", "third");
    auto first = b.take("q", 1h).value();
    auto second = b.take("q", 1h).value();
    check(first.payload == "first" && second.payload == "second", "FIFO");
    check(!b.take("q", 1h) && b.depth("q") == 2, "leased jobs count but are hidden");
    check(!b.ack("other", first.receipt) && !b.ack("q", id), "invalid acknowledgments");
    check(b.ack("q", second.receipt) && !b.ack("q", second.receipt), "ack once");
    check(b.ack("q", first.receipt) && b.depth("q") == 0, "drain queue");
    check(b.take("other", 1h).value().payload == "third", "independent queue");
}

void timers() {
    Broker b;
    auto delayed = b.push("q", "later", 50ms);
    check(!b.take("q", 1h) && !b.ack("q", delayed), "delayed job unavailable");
    b.push("q", "retry");
    auto first = b.take("q", 25ms).value();
    check(first.payload == "retry" && b.depth("q") == 2, "delay does not block FIFO");
    std::this_thread::sleep_for(65ms);
    check(!b.ack("q", first.receipt), "stale ack before retake");
    b.push("q", "last");
    auto retry = b.take("q", 1h).value();
    check(retry.payload == "retry" && retry.receipt != first.receipt, "fresh lease");
    check(!b.ack("q", first.receipt) && b.ack("q", retry.receipt), "stale ack after retake");
    check(b.take("q", 1h).value().payload == "later", "deadline order");
    check(b.take("q", 1h).value().payload == "last", "new push follows due jobs");

    b.set("key", "value", 20ms);
    b.push("sweep", "payload", 20ms);
    std::this_thread::sleep_for(30ms);
    b.sweep();
    check(b.size() == 0 && b.take("sweep", 1h).value().payload == "payload", "sweep");
}

template<typename Error, typename F>
void rejects(F operation, const char* message) {
    try {
        operation();
    } catch (const Error&) {
        return;
    }
    throw std::runtime_error(message);
}

void limits() {
    Broker b;
    std::vector<std::string> events;
    b.on_change = [&](const std::string& key, const std::string& action) {
        events.push_back(action + ":" + key);
    };
    b.set_limit(68);
    b.set("a", "1", 1h);
    b.set("a", "2");
    b.set("b", "3");
    check(b.bytes() == 68 && b.get("a") == "2", "logical size and touch");
    b.set("c", "4");
    check(!b.get("b"), "least recently read evicted");
    auto id = b.push("q", "p", 1h);
    check(!b.get("a") && b.bytes() == 68, "delayed push evicts KV");
    rejects<std::length_error>([&] { b.set("c", "xx"); }, "oversize overwrite");
    rejects<std::length_error>([&] { b.push("q", "xx"); }, "oversize push");
    rejects<std::length_error>([&] { b.set_limit(33); }, "limit below jobs");
    check(b.get("c") == "4" && b.depth("q") == 1 && b.bytes() == 68,
          "rejections are atomic");
    check(b.del("c") && !b.del("c"), "explicit delete");
    b.set("d", "", 10ms);
    std::this_thread::sleep_for(20ms);
    check(b.keys("").empty() && b.bytes() == 34, "scan expires keys");
    check(events == std::vector<std::string>{"set:a", "set:a", "set:b", "evict:b",
          "set:c", "evict:a", "del:c", "set:d", "expire:d"}, "notifications");
    check(b.push("q", "x") == id + 1, "failed push preserves next ID");
    auto lease = b.take("q", 1h).value();
    check(b.bytes() == 68 && b.ack("q", lease.receipt) && b.bytes() == 34,
          "lease retains charge until ack");
    b.set_limit(0);
    b.set("", "");
    b.push("", "");
    check(b.bytes() == 98, "empty entries charged");
    b.set_limit(66);
    check(b.size() == 0 && b.bytes() == 66, "lowering limit trims keys");
}

void snapshots() {
    Broker b;
    const std::string binary("a\0b", 3);
    b.set("p2", binary, 1h);
    b.set(binary, "");
    b.set("p1", "value");
    b.push("q", binary);
    const auto stale = b.take("q", 1h).value().receipt;
    b.push("q", "ready");
    b.push("q2", "delayed", 1h);
    b.push(binary, "");
    b.set("expired", "soon", 25ms);
    b.push("due", "second", 25ms);
    const auto last = b.push("due", "first", 10ms);
    const auto snapshot = b.dump();
    check(!b.take("q2", 1h), "dump preserves delay");
    std::this_thread::sleep_for(40ms);
    b.sweep();

    Broker restored;
    int changes = 0;
    restored.on_change = [&](const auto&, const auto&) { ++changes; };
    restored.set("discarded", "");
    restored.restore(snapshot);
    check(changes == 1 && restored.size() == 3 && restored.get(binary) == "" &&
          restored.get("p2") == binary && restored.pttl("p2") > 0 &&
          !restored.get("expired"), "snapshot KV and absolute TTL");
    check(restored.keys("p") == std::vector<std::string>{"p1", "p2"} &&
          restored.queues("q") == std::vector<std::string>{"q", "q2"}, "sorted scans");
    check(restored.bytes() == b.bytes(), "restored accounting");
    auto ready = restored.take("q", 1h).value();
    auto retry = restored.take("q", 1h).value();
    check(ready.receipt == last + 1 && ready.payload == "ready" &&
          retry.payload == binary && retry.receipt != stale &&
          !restored.ack("q", stale) && restored.ack("q", retry.receipt),
          "restore FIFO, lease recovery and ID continuity");
    check(restored.take("due", 1h).value().payload == "first" &&
          restored.take("due", 1h).value().payload == "second" &&
          !restored.take("q2", 1h) && restored.take(binary, 1h).value().payload.empty(),
          "absolute delay, timer order and binary queues");
    restored.del(binary);
    check(changes == 2, "observer retained");
}

void validation() {
    Broker source, target;
    source.set("a", "1");
    source.set("b", "2");
    source.get("a");
    auto snapshot = source.dump();
    target.set_limit(34);
    target.set("x", "3");
    for (std::size_t i = 0; i < snapshot.size(); ++i) {
        rejects<std::invalid_argument>([&] { target.restore(std::string_view(snapshot).substr(0, i)); },
                                       "truncated snapshot");
        auto corrupted = snapshot;
        corrupted[i] ^= 1;
        rejects<std::invalid_argument>([&] { target.restore(corrupted); }, "corrupt snapshot");
    }
    check(target.get("x") == "3", "failed restore preserves state");
    target.restore(snapshot);
    check(target.size() == 1 && target.get("a") == "1", "local limit and LRU restored");
    source.push("q", "large");
    rejects<std::length_error>([&] { target.restore(source.dump()); }, "jobs exceed local limit");
    check(target.get("a") == "1" && target.bytes() == 34, "failed restore preserves charge");
}

} // namespace

int main() {
    try {
        keys();
        fifo();
        timers();
        limits();
        snapshots();
        validation();
        std::cout << "Broker tests passed\n";
    } catch (const std::exception& e) {
        std::cerr << "Broker test failed: " << e.what() << '\n';
        return 1;
    }
}
