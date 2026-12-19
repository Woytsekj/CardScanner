# PostgreSQL scanner synchronization

When `CARD_SCANNER_DATABASE_BACKEND=postgres`, the server builds the desktop scanner's legacy `mtg_art_hashes.db` artifact from a PostgreSQL repeatable-read, read-only snapshot. The seven compatibility tables are streamed from cursors in bounded batches (currently 2,000 rows), written to a temporary SQLite file, checked for schema and SQLite integrity, and atomically published. A catalog revision and update timestamp form the cache key so one request downloads a consistent revision and the next request reuses the cached artifact until the PostgreSQL catalog changes.

The manifest and allow-listed downloads are protected by the signed-in CardScanner account session. Vendor-only accounts are rejected; no shared scanner API key is required or accepted. The manifest advertises file size, SHA-256, modification time, catalog row/hash counts, and revision. Download responses include a matching checksum header and disable shared caching. Export failure is reported only by the scanner manifest/download endpoint; it does not change normal inventory, deck, pricing, or PostgreSQL catalog transactions.

The desktop client already downloads to a temporary sibling, bounds the received bytes, checks manifest and response checksums, validates SQLite integrity/schema/row counts (and the TCGCSV JSON shape), then uses atomic replacement. The UI reloads in-memory card hashes and prices after a successful download. Regression coverage is in `scanner-client/tests/test_server_data_sync.py`.

The Android/PWA routes query and save through the PostgreSQL catalog/application modules rather than depending on the downloadable desktop artifact. The PostgreSQL scanner integration tests cover catalog search, account scoping, and idempotent scan writes in `tests/test_postgres_scanner.py`.

## Production sizing check

Do not use unit fixtures as proof of full production load capacity. Before enabling desktop synchronization for a large production catalog, run the benchmark against a disposable production-sized rehearsal database:

```bash
docker compose exec web python -m postgres.scripts.benchmark_postgres_catalog_export --output /data/.scanner-client-data/benchmark-mtg-art.db
```

The JSON report records elapsed export time, generated artifact size, printing/tag/hash row counts, and the benchmark process's peak resident memory. Also record the container's cgroup peak memory, CPU usage, free disk space, and available I/O while the run is active; process RSS does not include the rest of the container. Use the same `DATA_DIR` storage class and Docker memory/CPU limits planned for production. Remove the benchmark artifact after capturing the report.

The exporter uses named PostgreSQL server-side cursors and fetches bounded 2,000-row batches, so large query results are not buffered in full by the application cursor. The temporary SQLite file and final cached revision still require disk space, and the first export after a catalog update can be I/O intensive. Cache files live under `DATA_DIR/.scanner-client-data`; the server retains the newest two revision artifacts and prunes older revisions after a new snapshot is published.

### Completed rehearsal (2026-11-28)

A production-sized rehearsal export was run against the isolated
`cardscanner_pr55_dev` database. The rehearsal database measured 1,625 MB;
the production `cardscanner` database measured 1,504 MB, making the rehearsal
about 8% larger by database size. The benchmark output was written to the
same NFS export/storage class used by production. Both production and
rehearsal web containers had no explicit Docker CPU or memory limits.

| Measurement | Result |
| --- | ---: |
| Export duration | 78.792 seconds |
| SQLite artifact size | 300,613,632 bytes (about 286.7 MiB) |
| Benchmark process peak RSS | 53,540 KiB (about 52.3 MiB) |
| Sampled cgroup memory peak | 346,419,200 bytes (about 330.4 MiB) |
| Highest sampled CPU utilization | 99.47% (approximately one logical CPU) |
| CPU throttling recorded | None (`nr_throttled` remained 0 in samples) |
| Container OOM termination | No |

The export at catalog revision 101 contained 120,607 `card_art` rows,
125,784 `card_art_faces` rows, 120,064 pHashes, 16,491 tags, 515,627
art-tag assignments, 241,549 Oracle-tag assignments, 2,304 aliases, and
46,386 tag-closure rows. The generated SQLite file passed
`PRAGMA integrity_check` and its table counts matched the benchmark report.
The temporary artifact was removed after validation.

Docker reported zero block I/O and the container's `io.stat` exposed no
I/O counters during this run. Because the artifact was written over NFS,
these counters did not provide a reliable NFS throughput measurement; the
78.792-second wall time includes the export and NFS write. Available NFS
space remained approximately 1.3 TB before and after the run.

This rehearsal validates export behavior and resource use for a catalog
with a database footprint close to production. It does not measure
concurrent-user load, provide an NFS throughput figure, or guarantee
performance for larger future catalogs.
