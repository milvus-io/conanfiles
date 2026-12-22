#include <geos_c.h>

#include <atomic>
#include <cstdlib>
#include <iostream>
#include <thread>
#include <vector>

namespace {

// Verify that GEOS_init_r() does not clear a pending global interrupt request
// (libgeos/geos#1311, libgeos/geos#1634).
bool test_init_r_preserves_pending_interrupt() {
    GEOSContextHandle_t h1 = GEOS_init_r();
    GEOSWKTReader* reader = GEOSWKTReader_create_r(h1);
    GEOSGeometry* geom = GEOSWKTReader_read_r(h1, reader, "LINESTRING (0 0, 10 0)");
    if (geom == nullptr) {
        GEOSWKTReader_destroy_r(h1, reader);
        GEOS_finish_r(h1);
        std::cerr << "Failed to parse WKT line\n";
        return false;
    }

    GEOS_interruptRequest();

    // Creating an independent reentrant context must not cancel the pending request.
    GEOSContextHandle_t h2 = GEOS_init_r();

    GEOSGeometry* buffered = GEOSBuffer_r(h1, geom, 1.0, 8);
    GEOS_interruptCancel();

    if (buffered != nullptr) {
        GEOSGeom_destroy_r(h1, buffered);
    }
    GEOS_finish_r(h2);
    GEOSGeom_destroy_r(h1, geom);
    GEOSWKTReader_destroy_r(h1, reader);
    GEOS_finish_r(h1);

    if (buffered != nullptr) {
        std::cerr << "Expected GEOSBuffer_r to be interrupted, but GEOS_init_r cancelled the request\n";
        return false;
    }
    return true;
}

// Exercise concurrent GEOS_init_r()/GEOS_finish_r(), interruptible operations
// (Interrupt::process()), and concurrent geometry creation/destruction across
// independent per-thread contexts (GeometryFactory::_refCount addRef/dropRef,
// libgeos/geos#847, libgeos/geos#1307, milvus-io/milvus#55873).
bool test_concurrent_reentrant_contexts() {
    constexpr int kWorkerPairs = 4;
    std::atomic<bool> start{false};
    std::atomic<int> failures{0};
    std::vector<std::thread> threads;
    threads.reserve(kWorkerPairs * 2);

    for (int i = 0; i < kWorkerPairs; ++i) {
        threads.emplace_back([&start, &failures]() {
            while (!start.load(std::memory_order_acquire)) {
                std::this_thread::yield();
            }
            GEOSContextHandle_t ctx = GEOS_init_r();
            GEOSWKTReader* reader = GEOSWKTReader_create_r(ctx);
            GEOSGeometry* poly = GEOSWKTReader_read_r(
                ctx, reader, "POLYGON ((0 0, 0 10, 10 10, 10 0, 0 0))");
            if (poly == nullptr) {
                failures.fetch_add(1, std::memory_order_relaxed);
                GEOSWKTReader_destroy_r(ctx, reader);
                GEOS_finish_r(ctx);
                return;
            }
            for (int iter = 0; iter < 50; ++iter) {
                GEOSGeometry* pt = GEOSWKTReader_read_r(ctx, reader, "POINT (5 5)");
                GEOSGeometry* buf = GEOSBuffer_r(ctx, pt, 1.0, 8);
                if (pt == nullptr || buf == nullptr ||
                    GEOSIntersects_r(ctx, poly, buf) != 1 ||
                    GEOSEquals_r(ctx, pt, pt) != 1) {
                    failures.fetch_add(1, std::memory_order_relaxed);
                }
                if (buf != nullptr) {
                    GEOSGeom_destroy_r(ctx, buf);
                }
                if (pt != nullptr) {
                    GEOSGeom_destroy_r(ctx, pt);
                }
            }
            GEOSGeom_destroy_r(ctx, poly);
            GEOSWKTReader_destroy_r(ctx, reader);
            GEOS_finish_r(ctx);
        });

        threads.emplace_back([&start]() {
            while (!start.load(std::memory_order_acquire)) {
                std::this_thread::yield();
            }
            for (int iter = 0; iter < 100; ++iter) {
                GEOSContextHandle_t ctx = GEOS_init_r();
                GEOS_finish_r(ctx);
            }
        });
    }

    start.store(true, std::memory_order_release);
    for (auto& t : threads) {
        t.join();
    }
    return failures.load(std::memory_order_relaxed) == 0;
}

// Exercise concurrent read-only predicate evaluation across per-thread contexts
// on shared immutable geometries, including empty and nested-empty
// GeometryCollections whose Envelope::isNull() remains true after eager
// construction (milvus-io/milvus#55873).
bool test_concurrent_shared_empty_collections() {
    GEOSContextHandle_t shared_ctx = GEOS_init_r();
    GEOSWKTReader* shared_reader = GEOSWKTReader_create_r(shared_ctx);
    const char* wkts[] = {
        "POINT (1 1)",
        "MULTIPOLYGON (((0 0, 0 4, 4 4, 4 0, 0 0)), ((6 6, 6 8, 8 8, 8 6, 6 6)))",
        "GEOMETRYCOLLECTION (POINT (1 1), LINESTRING (0 0, 3 3))",
        "MULTIPOLYGON EMPTY",
        "GEOMETRYCOLLECTION (POINT (1 1), MULTIPOLYGON EMPTY)",
    };
    const char expected_intersects[] = {1, 1, 1, 0, 1};
    constexpr std::size_t kNumShared = sizeof(wkts) / sizeof(wkts[0]);

    std::vector<GEOSGeometry*> shared_geoms;
    shared_geoms.reserve(kNumShared);
    for (const char* wkt : wkts) {
        GEOSGeometry* g = GEOSWKTReader_read_r(shared_ctx, shared_reader, wkt);
        if (g == nullptr) {
            for (GEOSGeometry* prev : shared_geoms) {
                GEOSGeom_destroy_r(shared_ctx, prev);
            }
            GEOSWKTReader_destroy_r(shared_ctx, shared_reader);
            GEOS_finish_r(shared_ctx);
            std::cerr << "Failed to parse shared WKT: " << wkt << "\n";
            return false;
        }
        shared_geoms.push_back(g);
    }
    GEOSWKTReader_destroy_r(shared_ctx, shared_reader);

    constexpr int kReaders = 8;
    std::atomic<bool> start{false};
    std::atomic<int> failures{0};
    std::vector<std::thread> readers;
    readers.reserve(kReaders);

    for (int t = 0; t < kReaders; ++t) {
        readers.emplace_back([&]() {
            while (!start.load(std::memory_order_acquire)) {
                std::this_thread::yield();
            }
            GEOSContextHandle_t ctx = GEOS_init_r();
            GEOSWKTReader* reader = GEOSWKTReader_create_r(ctx);
            GEOSGeometry* probe = GEOSWKTReader_read_r(ctx, reader, "POINT (1 1)");
            GEOSGeometry* qbox = GEOSWKTReader_read_r(
                ctx, reader, "POLYGON ((0 0, 2 0, 2 2, 0 2, 0 0))");
            const GEOSPreparedGeometry* prep =
                qbox != nullptr ? GEOSPrepare_r(ctx, qbox) : nullptr;
            GEOSWKTReader_destroy_r(ctx, reader);

            if (probe == nullptr || qbox == nullptr || prep == nullptr) {
                failures.fetch_add(1, std::memory_order_relaxed);
            } else {
                for (int iter = 0; iter < 500; ++iter) {
                    for (std::size_t i = 0; i < kNumShared; ++i) {
                        char eq = GEOSEquals_r(ctx, shared_geoms[i], probe);
                        char inter = GEOSIntersects_r(ctx, shared_geoms[i], probe);
                        char pinter =
                            GEOSPreparedIntersects_r(ctx, prep, shared_geoms[i]);
                        if (eq != (i == 0 ? 1 : 0) ||
                            inter != expected_intersects[i] ||
                            pinter != expected_intersects[i]) {
                            failures.fetch_add(1, std::memory_order_relaxed);
                        }
                    }
                }
            }

            if (prep != nullptr) {
                GEOSPreparedGeom_destroy_r(ctx, prep);
            }
            if (qbox != nullptr) {
                GEOSGeom_destroy_r(ctx, qbox);
            }
            if (probe != nullptr) {
                GEOSGeom_destroy_r(ctx, probe);
            }
            GEOS_finish_r(ctx);
        });
    }

    start.store(true, std::memory_order_release);
    for (auto& r : readers) {
        r.join();
    }

    for (GEOSGeometry* g : shared_geoms) {
        GEOSGeom_destroy_r(shared_ctx, g);
    }
    GEOS_finish_r(shared_ctx);
    return failures.load(std::memory_order_relaxed) == 0;
}

}  // namespace

int main() {
    if (!test_concurrent_reentrant_contexts()) {
        return EXIT_FAILURE;
    }
    if (!test_concurrent_shared_empty_collections()) {
        return EXIT_FAILURE;
    }
    if (!test_init_r_preserves_pending_interrupt()) {
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}
