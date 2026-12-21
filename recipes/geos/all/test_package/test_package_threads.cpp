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

}  // namespace

int main() {
    if (!test_concurrent_reentrant_contexts()) {
        return EXIT_FAILURE;
    }
    if (!test_init_r_preserves_pending_interrupt()) {
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}
