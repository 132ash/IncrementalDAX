/* Host observations happen while workers are stopped, outside timed windows. */
#ifndef IDAX_IO_BOUNDARY_H
#define IDAX_IO_BOUNDARY_H
static void io_boundary(const char *phase, const char *workload, unsigned threads, unsigned bytes) {
    if (!getenv("IDAX_BENCH_BOUNDARIES")) return;
    printf("{\"test\":\"host_boundary\",\"phase\":\"%s\",\"workload\":\"%s\",\"threads\":%u,\"io_bytes\":%u}\n",
           phase, workload, threads, bytes);
    fflush(stdout);
    char reply[8];
    assert(fgets(reply, sizeof(reply), stdin) && reply[0] == '1');
}
#endif
