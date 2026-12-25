#include "sunstrike/metrics.hpp"

#include <iostream>
#include <stdexcept>

namespace {
using namespace std::chrono_literals;
using sunstrike::Metrics;

void check(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

std::string report(Metrics& metrics) {
    auto reply = metrics.execute({"METRICS"});
    auto end = reply.find("\r\n");
    check(reply.starts_with('$') && end != std::string::npos && reply.ends_with("\r\n"),
          "expected bulk string");
    auto json = reply.substr(end + 2, reply.size() - end - 4);
    check(reply.substr(1, end - 1) == std::to_string(json.size()), "incorrect RESP length");
    return json;
}

void validation() {
    Metrics m;
    auto empty = report(m);
    check(empty == R"({"window_s":60,"requests":0,"rps":0.000000,"p50_ms":0.000,"p95_ms":0.000,"p99_ms":0.000,"hits":0,"misses":0,"stale":0,"bypass":0,"errors":0,"bytes":0,"endpoints":[]})",
          "empty report");
    auto reject = [&](std::vector<std::string> args) {
        check(m.execute(args).starts_with("-ERR "), "expected error");
    };
    reject({});
    reject({"METRICS", "extra"});
    reject({"OBSERVE", "/", "1", "200", "0"});
    for (auto bad : {"-1", "1.5", "", " 1", "1x", "18446744073709551616"}) {
        reject({"OBSERVE", "/", bad, "200", "0", "hit"});
        reject({"OBSERVE", "/", "0", "200", bad, "hit"});
    }
    for (auto bad : {"99", "600", "200x", "-500"})
        reject({"OBSERVE", "/", "1", bad, "0", "hit"});
    reject({"OBSERVE", "/", "1", "200", "0", "other"});
    reject({"OBSERVE", "", "1", "200", "0", "hit"});
    reject({"OBSERVE", "\xff", "1", "200", "0", "hit"});
    reject({"OBSERVE", std::string(513, 'x'), "1", "200", "0", "hit"});
    check(report(m) == empty, "invalid observations mutated metrics");
    check(m.execute({"observe", "/", "0", "200", "18446744073709551615", "hit"}) == "+OK\r\n",
          "maximum byte count");
    reject({"OBSERVE", "/", "0", "200", "1", "hit"});
}

void summary() {
    Metrics m;
    const std::string route = "GET /\"\\\nπ";
    for (int i = 100; i >= 1; --i) {
        const char* cache[] = {"hit", "miss", "stale", "bypass"};
        check(m.execute({"OBSERVE", i <= 50 ? route : "POST /items/{id}",
                         std::to_string(i * 1000 + 123), i == 1 ? "400" : i == 100 ? "503" : "302",
                         "10", cache[i % 4]}) == "+OK\r\n", "observe");
    }
    check(report(m) ==
          R"({"window_s":60,"requests":100,"rps":1.666667,"p50_ms":50.123,"p95_ms":95.123,"p99_ms":99.123,)"
          R"("hits":25,"misses":25,"stale":25,"bypass":25,"errors":2,"bytes":1000,"endpoints":[)"
          R"({"route":"GET /\"\\\u000aπ","requests":50,"p95_ms":48.123,"hits":12,"misses":13,"errors":1},)"
          R"({"route":"POST /items/{id}","requests":50,"p95_ms":98.123,"hits":13,"misses":12,"errors":1}]})",
          "summary, nearest-rank percentiles and escaping");
}

Metrics::Clock::time_point now{};
void expiry() {
    Metrics m([] { return now; });
    auto empty = report(m);
    auto observe = [&](int id) {
        return m.execute({"OBSERVE", std::to_string(id), "1", "200", "5", "hit"});
    };
    for (int i = 0; i < 256; ++i) check(observe(i) == "+OK\r\n", "route capacity");
    now += 59999ms;
    check(observe(256).starts_with("-ERR "), "route cap");
    check(observe(1) == "+OK\r\n", "existing route at capacity");
    now += 1ms;
    check(observe(256) == "+OK\r\n", "expired routes released");
    auto json = report(m);
    check(json.starts_with("{\"window_s\":60,\"requests\":2,") &&
          json.find("\"bytes\":10,") != std::string::npos, "partial expiry");
    now += 60s;
    check(report(m) == empty, "full expiry");
}
} // namespace

int main() {
    validation();
    summary();
    expiry();
    std::cout << "metrics tests passed\n";
}
