# Odin DuckDB

Root package provides typed DuckDB helpers:

```odin
import duckdb "vendor/duckdb"
```

- `open`, `connect`, `close`, and `disconnect` manage ownership.
- `execute` accepts typed `Query_Param` values.
- `query` fills tagged structs into dynamic arrays.
- `prepare`, bind, step, value, and destroy helpers support manual statements.
- `last_error` returns the last operation's borrowed error text.

Query results own cloned strings and blobs. Delete those fields, then delete
the result array after use.

Raw C bindings live in `vendor/duckdb/raw`:

```odin
import duckdb_raw "vendor/duckdb/raw"
```

## Building Native Libraries

```sh
python3 build.py
```

Common options:

- `--target {host,android,ios,iossim}` (default: `host`)
- `--mode {all,shared,static}` (default: `all` for `host`/`android`, `static` for `ios`/`iossim`)
- `--arch <x64|arm64>` (auto-detected for `host`; default `arm64` for mobile)
- `--android-api <level>` (default: `ANDROID_API` env var or `34`)
- `--ios-min-os <version>` (default: `IOS_MIN_OS` / `IOS_SIM_MIN` env var or `18.0`)
- `--jobs <n>` (default: CPU count)
- `--verify-only` (check expected artifacts without building)
- `--dry-run` (print planned commands without executing them)
