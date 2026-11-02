/* One first and one resident sequential read of a verified file. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static double now(void) {
    struct timespec t;
    assert(!clock_gettime(CLOCK_MONOTONIC, &t));
    return t.tv_sec + t.tv_nsec * 1e-9;
}
int main(int argc, char **argv) {
    assert(argc == 2);
    int fd = open(argv[1], O_RDONLY);
    assert(fd >= 0);
    struct stat st;
    assert(!fstat(fd, &st) && st.st_size > 0 && !(st.st_size % 65536));
    unsigned char *buffer = malloc(65536);
    assert(buffer);
    for (int pass = 0; pass < 2; pass++) {
        double start = now();
        for (off_t offset = 0; offset < st.st_size; offset += 65536) {
            assert(pread(fd, buffer, 65536, offset) == 65536);
            assert(buffer[0] == 'Q' && buffer[65535] == 'Q');
        }
        double seconds = now() - start;
        printf("{\"test\":\"stream_read\",\"pass\":%d,\"bytes\":%lld,\"seconds\":%.9f,\"mib_s\":%.6f}\n",
               pass, (long long)st.st_size, seconds, st.st_size / seconds / 1048576.0);
    }
    free(buffer);
    close(fd);
    return 0;
}
