#include <s2n.h>
#include <s2n/unstable/cleanup.h>
#include <stdio.h>

int main(void) {
    s2n_fips_mode mode;
    if (s2n_init() != S2N_SUCCESS ||
        s2n_get_fips_mode(&mode) != S2N_SUCCESS ||
        mode != S2N_FIPS_MODE_ENABLED) {
        fprintf(stderr, "Expected s2n FIPS mode\n");
        return 1;
    }

    /* Mode alone was insufficient when the handshake hash allocation failed. */
    struct s2n_connection *conn = s2n_connection_new(S2N_CLIENT);
    if (conn == NULL) {
        fprintf(stderr, "Could not initialize s2n client: %s\n", s2n_strerror_name(s2n_errno));
        return 1;
    }
    if (s2n_connection_free(conn) != S2N_SUCCESS || s2n_cleanup_final() != S2N_SUCCESS) {
        return 1;
    }
    puts("s2n FIPS client initialized successfully");
    return 0;
}
