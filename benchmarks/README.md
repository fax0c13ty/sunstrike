# Local benchmark

From the repository root on Linux or macOS, use Python 3.8+ (standard library only):

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --target sunstrike
python3 benchmarks/bench.py -n 20 --warmup 2  # smoke check
python3 benchmarks/bench.py                  # 10,000 samples after 500 warmups per case
python3 benchmarks/bench.py --persistent --prefill-mib 4  # temporary WAL and 4 MiB of resident KV
```

Each run starts its own `build/sunstrike --port 0` and stops it on exit.
One loopback connection sends commands sequentially without pipelining.
SET overwrites one key with a fixed 64-byte value; GET reads it back.
One QUEUE operation includes QPUSH, QTAKE and QACK of a 64-byte job.

Throughput is completed operations per second. Latencies are nearest-rank
p50/p95/p99 in microseconds, including Python client work and reply validation.
Invalid replies fail the run. Compare runs on the same idle machine and build.
