# Reproduce on macOS with Rust and Python 3.10+

Use separate checkouts for b095f00 (parent), 16a34e1 (head, search only) and f499e41 (PR #123). Use a separate target directory per checkout.

For parent and head, copy the supplied filtered_search_perf.rs into kaeru-core/examples/ in disposable checkouts, creating the directory if needed. Run six paired rounds, alternating order. Compare stdout across all runs. Timings go to stderr.

    cargo run --locked --release -p kaeru-core --example filtered_search_perf -- --unrelated 4000 --repeats 11

For MCP, build b095f00 and f499e41 separately with cargo build --locked --release -p kaeru-mcp. Copy the two kaeru-mcp executables next to burst.py under the names base and ours. Run python3 burst.py on macOS. It uses temporary synthetic stores and loopback ports. The output folder contains compare.csv and raw.json. The included hygiene.csv contains just the two relevant builds from a four-build run, retaining their relative order.

Use medians of four rounds per scenario. Each round measures 32 sessions reading 64 notes each on a fresh copy of the same 1,024-note database. CPU includes two seconds of drain. Peak is the highest sampled CPU percentage per run, at about 50 ms intervals. On this Apple Silicon host, mach_timebase_info returned 125/3 ns per tick. The search harness uses a separate process CPU clock and is unchanged.
