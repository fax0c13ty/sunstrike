import socket
from contextlib import suppress


class BrokerError(Exception):
    """The broker returned a RESP error."""


class Connection:
    def __init__(self, address, timeout):
        self.sock = socket.create_connection(address, timeout)
        try:
            self.reader = self.sock.makefile("rb")
        except BaseException:
            self.sock.close()
            raise

    def close(self):
        # Wake a subscription reader before closing its buffered file.
        with suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self.reader.close()

    def request(self, *args):
        frame = bytearray(f"*{len(args)}\r\n", "ascii")
        for arg in args:
            data = arg.encode("utf-8")
            frame.extend(f"${len(data)}\r\n".encode("ascii"))
            frame.extend(data)
            frame.extend(b"\r\n")
        self.sock.sendall(frame)
        return self.read()

    def read(self):
        line = self.reader.readline()
        if not line.endswith(b"\r\n"):
            raise ConnectionError("Broker disconnected during RESP reply")
        tag, value = line[:1], line[1:-2]
        if tag == b"+":
            return value.decode()
        if tag == b"-":
            raise BrokerError(value.decode(errors="replace"))
        if tag == b":":
            return int(value)
        if tag in (b"*", b"$"):
            size = int(value)
            if size == -1:
                return None
            if size < 0:
                raise ConnectionError("Invalid RESP length")
            if tag == b"*":
                return [self.read() for _ in range(size)]
            data = self.reader.read(size + 2)
            if len(data) != size + 2 or not data.endswith(b"\r\n"):
                raise ConnectionError("Incomplete RESP bulk string")
            return data[:-2].decode()
        raise ConnectionError("Unknown RESP reply type")
