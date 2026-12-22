// Diagnostic fixture only. Trace one guest writer, in a private trace instance.
#include <sys/mount.h>

static const char *functions[] = {
    "ksys_pwrite64", "vfs_write", "ext4_file_write_iter", "ext4_buffered_write_iter",
    "generic_perform_write", "idax_catalog_dirty", "idax_cache_write_begin",
    "idax_cache_write_end", "ext4_da_write_begin", "ext4_da_write_end",
    "__filemap_get_folio_mpol", "ext4_map_blocks", "copy_folio_from_iter_atomic",
    "fault_in_readable", "shmem_fault", "ext4_sync_file", "file_write_and_wait_range",
    "jbd2_log_wait_commit", "blkdev_issue_flush", "balance_dirty_pages_ratelimited",
};
#define NUM_FUNCS (sizeof(functions)/sizeof(*functions))
static char directory[] = "/dev/shm/split-XXXXXX";
static int available[NUM_FUNCS];
static int instance = -1, top = -1;

static void setting(const char *path, const char *value)
{
    int fd = openat(instance, path, O_WRONLY|O_TRUNC);
    REQUIRE(fd >= 0);
    while (*value) {
        ssize_t n = write(fd,value,strlen(value));
        if (n <= 0) fprintf(stderr,"tracefs setting %s: %zd\n",path,n);
        REQUIRE(n > 0);
        value += n;
    }
    REQUIRE(!close(fd));
}

static void marker(unsigned i)
{
    if (i == 1) {
        char pid[32], selected[1024] = {0};
        snprintf(pid,sizeof(pid),"%d",getpid());
        REQUIRE(mkdtemp(directory) && !mount("tracefs",directory,"tracefs",0,NULL));
        top = open(directory,O_RDONLY|O_DIRECTORY);
        REQUIRE(top >= 0 && !mkdirat(top,"instances/split",0700));
        instance = openat(top,"instances/split",O_RDONLY|O_DIRECTORY);
        REQUIRE(instance >= 0);
        setting("tracing_on","0");
        setting("buffer_size_kb","4096");
        setting("set_ftrace_pid",pid);
        FILE *in = fdopen(openat(top,"available_filter_functions",O_RDONLY),"r");
        REQUIRE(in);
        char row[512];

        while (fgets(row,sizeof(row),in)) {
            row[strcspn(row," \t\n")] = 0;
            for (size_t j=0;j<NUM_FUNCS;j++)
                if (!strcmp(row,functions[j])) available[j]=1;
        }
        REQUIRE(!ferror(in) && !fclose(in));
        for (size_t j=0; j<NUM_FUNCS; j++) {
            if (!available[j]) continue;
            REQUIRE(strlen(selected)+strlen(functions[j])+2 <= sizeof(selected));
            strcat(strcat(selected,functions[j]),"\n");
        }
        REQUIRE(strlen(selected));
        setting("set_ftrace_filter",selected);
        setting("current_tracer","function_graph");
        setting("options/funcgraph-tail","1");
        setting("options/sleep-time","1");
        setting("tracing_on","1");
    } else if (i == 4) {
        setting("tracing_on","0");
    }
}

static void milestones(void)
{
    FILE *trace = fdopen(openat(instance,"trace",O_RDONLY),"r");
    REQUIRE(trace);
    char row[512];
    unsigned count[NUM_FUNCS] = {0}, kept = 0, written = 0;
    double sum[NUM_FUNCS] = {0};
    for (int cpu=0; cpu<2; cpu++) {
        char path[64];
        snprintf(path,sizeof(path),"per_cpu/cpu%d/stats",cpu);
        FILE *stats = fdopen(openat(instance,path,O_RDONLY),"r");
        REQUIRE(stats);
        unsigned entries = 0, overrun = 0, dropped = 0, commit = 0, fields = 0;
        while (fgets(row,sizeof(row),stats)) {
            if (sscanf(row,"entries: %u",&entries)==1 ||
                sscanf(row,"overrun: %u",&overrun)==1 ||
                sscanf(row,"commit overrun: %u",&commit)==1 ||
                sscanf(row,"dropped events: %u",&dropped)==1) fields++;
        }
        REQUIRE(fields == 4 && !ferror(stats) && !fclose(stats));
        kept += entries;
        written += entries + overrun + dropped + commit;
    }
    while (fgets(row,sizeof(row),trace)) {
        if (*row == '#') continue;
        char *pipe = strchr(row,'|'), *duration = strchr(row,')');
        if (!pipe || !duration || duration >= pipe || !strstr(duration," us")) continue;
        char name[128] = {0};
        if (sscanf(pipe+1," } /* %127[a-zA-Z0-9_]",name) != 1 &&
            sscanf(pipe+1," %127[a-zA-Z0-9_]",name) != 1) continue;
        duration += 1 + strspn(duration+1, " \t+!#*$@");
        for (size_t j=0;j<NUM_FUNCS;j++) {
            if (strcmp(functions[j],name)) continue;
            count[j]++;
            sum[j] += strtod(duration,NULL);
        }
    }
    REQUIRE(!ferror(trace) && !fclose(trace));
    setting("current_tracer","nop");
    REQUIRE(!close(instance) && !unlinkat(top,"instances/split",AT_REMOVEDIR));
    REQUIRE(!close(top) && !umount(directory) && !rmdir(directory));
    printf("\"kept\":%u,\"written\":%u,\"functions\":{",kept,written);
    for (size_t j=0;j<NUM_FUNCS;j++)
        printf("%s\"%s\":[%u,%.3f,%d]",j?",":"",functions[j],count[j],sum[j],available[j]);
    printf("},");
}
