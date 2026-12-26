#include "sunstrike/journal.hpp"

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>
#include <unistd.h>

namespace fs = std::filesystem;
using sunstrike::Journal;

namespace {

void check(bool ok, const char* message) {
    if (!ok) throw std::runtime_error(message);
}

struct Sandbox {
    fs::path root;
    Sandbox() {
        auto pattern = (fs::temp_directory_path() / "sunstrike-journal-XXXXXX").string();
        check(::mkdtemp(pattern.data()) != nullptr, "mkdtemp");
        root = pattern;
    }
    ~Sandbox() {
        std::error_code ec;
        fs::remove_all(root, ec);
    }
};

void roundTrip(const fs::path& dir) {
    const std::string binary("a\0\xff\n", 4);
    {
        Journal j(dir.string());
        check(!j.load(), "new journal");
        bool locked = false;
        try {
            Journal second(dir.string());
        } catch (const std::system_error&) {
            locked = true;
        }
        check(locked, "exclusive directory lock");
        j.append("");
        check(j.load() == "", "empty state is present");
        j.append(binary);
    }
    {
        Journal j(dir.string());
        check(j.load() == binary, "binary recovery");
        j.checkpoint(binary);
        check(fs::file_size(dir / "sunstrike.wal") == 0, "WAL reset");
    }
    check(Journal(dir.string()).load() == binary, "binary snapshot");
    Journal(dir.string()).append("later");
    check(Journal(dir.string()).load() == "later", "append without load");
}

void interruptedCheckpoint(const fs::path& dir) {
    auto wal = dir / "sunstrike.wal";
    const std::string base(4096, 'x');
    {
        Journal j(dir.string());
        j.checkpoint(base);
        j.append(base + "old");
        j.append(base + "older than snapshot");
        fs::copy_file(wal, dir / "previous");
        j.checkpoint("new");
    }
    fs::rename(dir / "previous", wal);
    {
        Journal j(dir.string());
        check(j.load() == "new", "stale WAL rolled back snapshot");
        check(fs::file_size(wal) == 0, "stale delta chain not removed");
        j.append("latest");
    }
    check(Journal(dir.string()).load() == "latest", "reuse after interrupted checkpoint");
}

void tornAppend(const fs::path& dir, const std::string& safe, const std::string& next) {
    auto wal = dir / "sunstrike.wal";
    Journal(dir.string()).append(safe);
    auto prefix = fs::file_size(wal);
    Journal(dir.string()).append(next);
    auto size = fs::file_size(wal);
    fs::copy_file(wal, dir / "complete");
    for (auto cut = prefix + 1; cut < size; ++cut) {
        fs::copy_file(dir / "complete", wal, fs::copy_options::overwrite_existing);
        fs::resize_file(wal, cut);
        Journal j(dir.string());
        check(j.load() == safe, "recover every partial frame");
        check(fs::file_size(wal) == prefix, "trim incomplete frame");
    }
    Journal(dir.string()).append(safe + "repaired");
    check(Journal(dir.string()).load() == safe + "repaired", "reuse repaired WAL");
}

void rejectCorruption(const fs::path& dir, const fs::path& file, std::streamoff offset) {
    {
        std::fstream io(file, std::ios::binary | std::ios::in | std::ios::out);
        io.exceptions(std::ios::badbit | std::ios::failbit);
        io.seekg(offset);
        char c;
        io.get(c);
        io.seekp(offset);
        io.put(static_cast<char>(c ^ 1));
        io.close();
    }
    auto size = fs::file_size(file);
    bool rejected = false;
    try {
        Journal(dir.string()).load();
    } catch (const std::runtime_error&) {
        rejected = true;
    }
    check(rejected && fs::file_size(file) == size, "corruption silently discarded");
}

void incremental(const fs::path& dir) {
    const auto wal = dir / "sunstrike.wal";
    std::string data(1024 * 1024, 'a');
    const auto center = data.size() / 2;
    {
        Journal j(dir.string());
        j.append(data);
        const auto full = fs::file_size(wal);
        check(full == data.size() + 32, "initial v1 full frame");
        data[center] = '\0';
        j.append(data);
        data.insert(center, "\xff\0", 2);
        j.append(data);
        data.erase(12, 5);
        j.append(data);
        j.append(data);
        check(fs::file_size(wal) - full < 512, "small edits rewrote large image");
    }
    check(Journal(dir.string()).load() == data, "mixed full and delta recovery");
}

void checkpointDelta(const fs::path& dir) {
    const auto wal = dir / "sunstrike.wal";
    const auto snapshot = dir / "sunstrike.snapshot";
    std::string data(1024 * 1024, 'a');
    Journal(dir.string()).checkpoint(data);
    fs::copy_file(snapshot, dir / "base");
    data.back() = 'z';
    Journal(dir.string()).append(data);
    check(fs::file_size(wal) < 128, "delta from recovered checkpoint");
    check(Journal(dir.string()).load() == data, "checkpoint delta recovery");

    // Substitute another valid snapshot at the same sequence number.
    auto other = dir / "other";
    Journal(other.string()).checkpoint(std::string(data.size(), 'b'));
    fs::copy_file(other / "sunstrike.snapshot", snapshot, fs::copy_options::overwrite_existing);
    bool rejected = false;
    try {
        Journal(dir.string()).load();
    } catch (const std::runtime_error&) {
        rejected = true;
    }
    check(rejected, "delta applied to unrelated checkpoint");
    fs::rename(dir / "base", snapshot);
    rejectCorruption(dir, wal, 52);
}

void operations(const fs::path& dir) {
    const auto wal = dir / "sunstrike.wal";
    std::string edits;
    {
        Journal j(dir.string());
        j.checkpoint("base");
        check(j.append_changes("first"), "operation append");
        check(j.append_changes("second"), "second operation");
    }
    const auto size = fs::file_size(wal);
    fs::copy_file(wal, dir / "full");
    for (auto cut = size - 41; cut < size; ++cut) {
        fs::copy_file(dir / "full", wal, fs::copy_options::overwrite_existing);
        fs::resize_file(wal, cut);
        Journal j(dir.string());
        check(j.load(edits) == "base" && edits == "first", "torn operation");
    }
    fs::copy_file(dir / "full", wal, fs::copy_options::overwrite_existing);
    {
        Journal j(dir.string());
        check(j.load(edits) == "base" && edits == "firstsecond", "ordered replay");
        check(!j.append_changes(std::string(16 * 1024 * 1024, 'x')), "request compaction");
    }
    {
        std::fstream io(wal, std::ios::binary | std::ios::in | std::ios::out);
        io.seekp(-1, std::ios::end);
        io.put('X');
    }
    bool rejected = false;
    try {
        Journal(dir.string()).load(edits);
    } catch (const std::runtime_error&) {
        rejected = true;
    }
    check(rejected && fs::file_size(wal) == size, "corrupt operation not rejected");
}

void compact(const fs::path& dir) {
    std::string data(1024 * 1024, 'a');
    {
        Journal j(dir.string());
        for (int i = 0; i < 18; ++i) {
            data[0] = static_cast<char>(i);
            data.back() = static_cast<char>(i); // no common prefix or suffix
            j.append(data);
        }
    }
    check(fs::exists(dir / "sunstrike.snapshot"), "automatic snapshot");
    check(fs::file_size(dir / "sunstrike.wal") < 16 * 1024 * 1024, "bounded WAL");
    check(Journal(dir.string()).load() == data, "recovery after compaction");
}

} // namespace

int main() {
    try {
        Sandbox box;
        roundTrip(box.root / "nested" / "data");
        interruptedCheckpoint(box.root / "interrupted");
        tornAppend(box.root / "torn", "safe", "next");
        const std::string base(128, 'x');
        tornAppend(box.root / "torn-delta", base, base + "delta");
        incremental(box.root / "incremental");
        operations(box.root / "operations");
        checkpointDelta(box.root / "checkpoint-delta");
        for (int offset : {7, 16, 32}) {
            auto dir = box.root / std::to_string(offset);
            Journal(dir.string()).append("data");
            rejectCorruption(dir, dir / "sunstrike.wal", offset);
        }
        auto dir = box.root / "snapshot";
        Journal(dir.string()).checkpoint("data");
        rejectCorruption(dir, dir / "sunstrike.snapshot", 32);
        compact(box.root / "compact");
        std::cout << "journal tests passed\n";
    } catch (const std::exception& e) {
        std::cerr << "journal test: " << e.what() << '\n';
        return 1;
    }
}
