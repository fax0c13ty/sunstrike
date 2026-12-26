#include "sunstrike/journal.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdint>
#include <filesystem>
#include <limits>
#include <stdexcept>
#include <system_error>
#include <utility>

#ifdef _WIN32
#include <windows.h>
#else
#include <fcntl.h>
#include <stdio.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace sunstrike {
namespace {

using U64 = std::uint64_t;
constexpr U64 walLimit = 16 * 1024 * 1024;
constexpr char snapshot[] = "sunstrike.snapshot";
constexpr char temporary[] = "sunstrike.snapshot.tmp";
constexpr std::string_view walMagic = "SSWAL001";
constexpr std::string_view deltaMagic = "SSWAL002";
constexpr std::string_view mutationMagic = "SSWAL003";
constexpr std::string_view snapMagic = "SSSNP001";

#ifdef _WIN32
[[noreturn]] void fail(const char* what) {
    throw std::system_error(static_cast<int>(GetLastError()), std::system_category(), what);
}

struct File {
    HANDLE handle;
    File(const std::filesystem::path& path, DWORD mode)
        : handle(CreateFileW(path.c_str(), mode == OPEN_EXISTING ? GENERIC_READ : GENERIC_READ | GENERIC_WRITE,
                             0, nullptr, mode, FILE_FLAG_OPEN_REPARSE_POINT, nullptr)) {
        if (handle == INVALID_HANDLE_VALUE) {
            if (mode == OPEN_EXISTING && GetLastError() == ERROR_FILE_NOT_FOUND) return;
            fail("open journal file");
        }
        BY_HANDLE_FILE_INFORMATION info{};
        if (!GetFileInformationByHandle(handle, &info) || info.nNumberOfLinks != 1 ||
            (info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT))) {
            CloseHandle(handle);
            throw std::runtime_error("expected private regular journal file");
        }
    }
    File(const File&) = delete;
    File& operator=(const File&) = delete;
    ~File() { if (handle != INVALID_HANDLE_VALUE) CloseHandle(handle); }

    void sync() const {
        if (!FlushFileBuffers(handle)) fail("journal flush");
    }
    U64 size() const {
        LARGE_INTEGER length{};
        if (!GetFileSizeEx(handle, &length)) fail("journal size");
        return static_cast<U64>(length.QuadPart);
    }
    void seek(U64 offset) const {
        LARGE_INTEGER position{};
        position.QuadPart = static_cast<LONGLONG>(offset);
        if (!SetFilePointerEx(handle, position, nullptr, FILE_BEGIN)) fail("journal seek");
    }
    void truncate(U64 length) const {
        seek(length);
        if (!SetEndOfFile(handle)) fail("journal truncate");
        sync();
    }
    void write(std::string_view data) const {
        seek(size());
        while (!data.empty()) {
            DWORD count = 0;
            const auto chunk = static_cast<DWORD>(std::min<std::size_t>(data.size(), 1 << 20));
            if (!WriteFile(handle, data.data(), chunk, &count, nullptr)) fail("journal write");
            if (!count) throw std::runtime_error("short journal write");
            data.remove_prefix(count);
        }
    }
    std::string read(U64 offset, U64 length) const {
        seek(offset);
        std::string data(length, '\0');
        for (std::size_t done = 0; done < data.size();) {
            DWORD count = 0;
            const auto chunk = static_cast<DWORD>(std::min<std::size_t>(data.size() - done, 1 << 20));
            if (!ReadFile(handle, data.data() + done, chunk, &count, nullptr)) fail("journal read");
            if (!count) throw std::runtime_error("unexpected journal EOF");
            done += count;
        }
        return data;
    }
};

std::filesystem::path prepare(const std::string& directory) {
    auto path = std::filesystem::absolute(directory);
    std::filesystem::create_directories(path);
    return path;
}
#else
[[noreturn]] void fail(const char* what) {
    throw std::system_error(errno, std::generic_category(), what);
}

struct File {
    int fd;
    explicit File(int descriptor) : fd(descriptor) {}
    File(const File&) = delete;
    File& operator=(const File&) = delete;
    ~File() { if (fd >= 0) ::close(fd); }

    void sync() const {
        while (::fsync(fd) < 0) {
            if (errno != EINTR) fail("journal fsync");
        }
    }

    U64 size() const {
        struct stat st{};
        if (::fstat(fd, &st) < 0) fail("journal stat");
        if (!S_ISREG(st.st_mode) || st.st_nlink != 1) {
            throw std::runtime_error("expected private regular journal file");
        }
        return static_cast<U64>(st.st_size);
    }

    void truncate(U64 length) const {
        if (::ftruncate(fd, static_cast<off_t>(length)) < 0) fail("journal truncate");
        sync();
    }

    void write(std::string_view data) const {
        while (!data.empty()) {
            auto n = ::write(fd, data.data(), std::min<std::size_t>(data.size(), 1 << 20));
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) fail("journal write");
            if (!n) throw std::runtime_error("short journal write");
            data.remove_prefix(static_cast<std::size_t>(n));
        }
    }

    std::string read(U64 offset, U64 length) const {
        if (length > std::string{}.max_size()) throw std::length_error("journal image too large");
        std::string data(static_cast<std::size_t>(length), '\0');
        for (std::size_t done = 0; done < data.size();) {
            auto n = ::pread(fd, data.data() + done,
                             std::min<std::size_t>(data.size() - done, 1 << 20),
                             static_cast<off_t>(offset + done));
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) fail("journal read");
            if (!n) throw std::runtime_error("unexpected journal EOF");
            done += static_cast<std::size_t>(n);
        }
        return data;
    }
};

int openDirectory(const std::filesystem::path& path) {
    int fd = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) fail("open journal directory");
    return fd;
}

int prepare(const std::string& directory) {
    namespace fs = std::filesystem;
    if (directory.empty() || directory.find('\0') != std::string::npos) {
        throw std::invalid_argument("invalid journal directory");
    }
    fs::path path = fs::absolute(directory);
    fs::path ancestor = path;
    while (!fs::exists(ancestor)) ancestor = ancestor.parent_path();
    fs::create_directories(path);
    // Persist each new directory entry, including nested parents.
    for (auto p = path; p != ancestor; p = p.parent_path()) {
        File(openDirectory(p.parent_path())).sync();
    }
    return openDirectory(path);
}

int openFile(int directory, const char* name, int flags) {
    int fd = ::openat(directory, name, flags | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, 0600);
    if (fd < 0) fail(name);
    return fd;
}

#endif

std::uint32_t crc(std::string_view bytes) {
    static constexpr auto table = [] {
        std::array<std::uint32_t, 256> t{};
        for (std::uint32_t i = 0; i < t.size(); ++i) {
            auto v = i;
            for (int j = 0; j < 8; ++j) v = (v >> 1) ^ ((v & 1) ? 0xedb88320u : 0u);
            t[i] = v;
        }
        return t;
    }();
    std::uint32_t v = 0xffffffffu;
    for (char c : bytes) v = table[(v ^ static_cast<unsigned char>(c)) & 255] ^ (v >> 8);
    return ~v;
}

// Little endian: type/version (8), sequence (8), length (8), payload CRC32
// (4), header CRC32 (4). Validate length before treating short data as torn.
constexpr U64 headerSize = 32;

void put(std::string& out, U64 value, int width) {
    for (int i = 0; i < width; ++i, value >>= 8) out.push_back(static_cast<char>(value & 255));
}

U64 get(std::string_view bytes) {
    U64 value = 0;
    for (auto i = bytes.rbegin(); i != bytes.rend(); ++i) {
        value = (value << 8) | static_cast<unsigned char>(*i);
    }
    return value;
}

std::uint32_t record(const File& file, std::string_view magic, U64 sequence, std::string_view payload) {
    const auto checksum = crc(payload);
    std::string header(magic);
    put(header, sequence, 8);
    put(header, payload.size(), 8);
    put(header, checksum, 4);
    put(header, crc(header), 4);
    file.write(header);
    file.write(payload);
    file.sync();
    return checksum;
}

void require(bool valid) {
    if (!valid) throw std::runtime_error("corrupt or unsupported journal");
}

struct Image {
    U64 sequence = 0;
    std::uint32_t checksum = 0;
    std::optional<std::string> data;
};

// V2 payload: previous frame's payload CRC (4), retained prefix and suffix
// lengths (8 each), then literal replacement bytes. Including the previous
// CRC chains deltas back to a full image without rehashing it on each replay.
constexpr U64 deltaHeader = 20;

std::optional<std::string> delta(const Image& image, std::string_view state, U64 limit) {
    if (!image.data || state.size() <= deltaHeader) return std::nullopt;
    std::string_view old = *image.data;
    const auto common = std::min(old.size(), state.size());
    std::size_t prefix = 0, suffix = 0;
    while (prefix < common && old[prefix] == state[prefix]) ++prefix;
    while (suffix < common - prefix &&
           old[old.size() - suffix - 1] == state[state.size() - suffix - 1]) ++suffix;
    const auto middle = state.substr(prefix, state.size() - prefix - suffix);
    if (deltaHeader + middle.size() >= std::min<U64>(state.size(), limit)) return std::nullopt;
    std::string payload;
    put(payload, image.checksum, 4);
    put(payload, prefix, 8);
    put(payload, suffix, 8);
    payload.append(middle);
    return payload;
}

void applyDelta(Image& image, std::string_view payload) {
    require(image.data && get(payload.substr(0, 4)) == image.checksum);
    const auto prefix = get(payload.substr(4, 8));
    const auto suffix = get(payload.substr(12, 8));
    auto& state = *image.data;
    require(prefix <= state.size() && suffix <= state.size() - prefix);
    state.replace(prefix, state.size() - prefix - suffix, payload.substr(deltaHeader));
}

// Returns the length of the valid prefix. Only a partial last WAL frame
// may be discarded; even the final complete record must pass both CRCs.
U64 scan(const File& file, bool isSnapshot, Image& image, std::string* changes = nullptr) {
    const auto magic = isSnapshot ? snapMagic : walMagic;
    const U64 size = file.size();
    const U64 base = image.sequence;
    U64 previous = 0;
    U64 pos = 0;
    while (pos < size) {
        auto buffer = file.read(pos, std::min(headerSize, size - pos));
        std::string_view header(buffer);
        const bool patch = !isSnapshot && header.substr(0, 8) == deltaMagic.substr(0, header.size());
        const bool mutation = !isSnapshot && header.substr(0, 8) == mutationMagic.substr(0, header.size());
        require(patch || mutation || header.substr(0, 8) == magic.substr(0, header.size()));
        if (header.size() < 16) break;
        U64 sequence = get(header.substr(8, 8));
        require(sequence != 0);
        if (!isSnapshot) {
            if (previous) require(sequence == previous + 1);
            else require(sequence <= base || sequence == base + 1);
            require(sequence != base);
        }
        if (header.size() < headerSize) break;
        require(crc(header.substr(0, 28)) == get(header.substr(28)));
        U64 length = get(header.substr(16, 8));
        if (!isSnapshot) require(length < walLimit);
        if (patch) require(length >= deltaHeader);
        if (mutation) require(length > 4);
        if (length > size - pos - headerSize) break;
        auto data = file.read(pos + headerSize, length);
        const auto checksum = crc(data);
        require(checksum == get(header.substr(24, 4)));
        // Stale frames still need valid CRCs, but their base snapshot may
        // already have been replaced. Never apply them to the new image.
        if (sequence > image.sequence) {
            if (mutation) {
                require(changes && get(std::string_view(data).substr(0, 4)) == image.checksum);
                changes->append(data, 4);
            } else {
                require(!changes || changes->empty());
                if (patch) applyDelta(image, data);
                else image.data = std::move(data);
            }
            image.sequence = sequence;
            image.checksum = checksum;
        }
        previous = sequence;
        pos += headerSize + length;
        if (isSnapshot) require(pos == size);
    }
    if (isSnapshot) require(previous && pos == size);
    return pos;
}

} // namespace

struct Journal::Impl {
#ifdef _WIN32
    std::filesystem::path directory;
#else
    File directory;
#endif
    File lock;
    File wal;
    Image current;
    U64 bytes = 0;
    bool ready = false;
    bool failed = false;
    bool operation_mode = false;

    explicit Impl(const std::string& path)
        : directory(prepare(path)),
#ifdef _WIN32
          // Zero sharing in CreateFileW gives the lock file exclusive ownership.
          lock(directory / "sunstrike.lock", OPEN_ALWAYS),
          wal(directory / "sunstrike.wal", OPEN_ALWAYS) {}
#else
          lock(openFile(directory.fd, "sunstrike.lock", O_RDWR | O_CREAT)),
          wal(-1) {
        lock.size();
        if (::flock(lock.fd, LOCK_EX | LOCK_NB) < 0) fail("lock journal");
        wal.fd = openFile(directory.fd, "sunstrike.wal", O_RDWR | O_APPEND | O_CREAT);
        directory.sync();
    }
#endif

    void recover(std::string* changes = nullptr) {
        if (failed) throw std::runtime_error("journal failure; reopen required");
        failed = true;
        Image image;
#ifdef _WIN32
        File snap(directory / snapshot, OPEN_EXISTING);
        if (snap.handle != INVALID_HANDLE_VALUE) scan(snap, true, image);
#else
        File snap(::openat(directory.fd, snapshot, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK));
        if (snap.fd >= 0) scan(snap, true, image);
        else if (errno != ENOENT) fail("open journal snapshot");
#endif

        U64 base = image.sequence;
        bytes = scan(wal, false, image, changes);
        // Crash after snapshot rename but before WAL reset: the snapshot
        // owns a newer sequence than every frame in the old WAL.
        if (base == image.sequence) bytes = 0;
        if (bytes != wal.size()) wal.truncate(bytes);
        current = std::move(image);
        operation_mode = changes != nullptr;
        ready = true;
        failed = false;
    }

    bool append_changes(std::string_view changes) {
        if (failed || !ready) throw std::runtime_error("load journal before appending changes");
        if (changes.empty()) throw std::logic_error("empty broker mutation");
        if (bytes + headerSize + 4 + changes.size() >= walLimit) return false;
        if (current.sequence == std::numeric_limits<U64>::max()) throw std::overflow_error("journal full");
        operation_mode = true;
        current.data.reset();
        std::string payload;
        put(payload, current.checksum, 4);
        payload += changes;
        failed = true;
        current.checksum = record(wal, mutationMagic, ++current.sequence, payload);
        bytes += headerSize + payload.size();
        failed = false;
        return true;
    }

    void commit(std::string_view state, bool compact) {
        if (failed) throw std::runtime_error("journal failure; reopen required");
        if (!ready) recover();
        if (operation_mode && !compact) throw std::logic_error("cannot mix image and operation appends");
        if (current.sequence == std::numeric_limits<U64>::max()) throw std::overflow_error("journal full");
        const U64 limit = compact || bytes + headerSize >= walLimit ? 0 : walLimit - bytes - headerSize;
        auto patch = limit ? delta(current, state, limit) : std::nullopt;
        const std::string_view payload = patch ? std::string_view(*patch) : state;
        failed = true;
        const auto sequence = ++current.sequence;
        if (payload.size() >= limit) {
            // Never truncate a leftover temp inode; remove its reserved name.
#ifdef _WIN32
            const auto path = directory / temporary;
            std::filesystem::remove(path);
            {
                File temp(path, CREATE_NEW);
                current.checksum = record(temp, snapMagic, sequence, state);
            }
            if (!MoveFileExW(path.c_str(), (directory / snapshot).c_str(),
                             MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) fail("rename snapshot");
#else
            if (::unlinkat(directory.fd, temporary, 0) < 0 && errno != ENOENT) fail("remove temp");
            File temp(openFile(directory.fd, temporary, O_WRONLY | O_CREAT | O_EXCL));
            current.checksum = record(temp, snapMagic, sequence, state);
            if (::renameat(directory.fd, temporary, directory.fd, snapshot) < 0) fail("rename snapshot");
            directory.sync();
#endif
            wal.truncate(0);
            bytes = 0;
        } else {
            current.checksum = record(wal, patch ? deltaMagic : walMagic, sequence, payload);
            bytes += headerSize + payload.size();
        }
        if (!operation_mode) current.data = state;
        failed = false;
    }
};

Journal::Journal(const std::string& directory) : impl_(std::make_unique<Impl>(directory)) {}
Journal::~Journal() = default;
std::optional<std::string> Journal::load() {
    impl_->recover();
    return impl_->current.data;
}
std::optional<std::string> Journal::load(std::string& changes) {
    changes.clear();
    impl_->recover(&changes);
    return std::move(impl_->current.data);
}
bool Journal::append_changes(std::string_view changes) { return impl_->append_changes(changes); }
void Journal::append(std::string_view state) { impl_->commit(state, false); }
void Journal::checkpoint(std::string_view state) { impl_->commit(state, true); }

} // namespace sunstrike
