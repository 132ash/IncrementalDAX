#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/capability.h>
#include <sched.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

#define PAGE 4096U
static void die(const char *s) {
  perror(s);
  exit(1);
}
static void check(int ok, const char *s) {
  if (!ok) {
    fprintf(stderr, "%s\n", s);
    exit(1);
  }
}
static void diagnostic_pause(const char *stage) {
  char reply[16];
  if (puts(stage) == EOF || fflush(stdout))
    die("diagnostic marker");
  check(fgets(reply, sizeof(reply), stdin) != NULL &&
            !strcmp(reply, "CONTINUE\n"),
        "diagnostic continue");
}
static uint64_t locked_bytes(void) {
  FILE *status = fopen("/proc/self/status", "r");
  char line[256];
  uint64_t kib = UINT64_MAX;
  if (!status)
    die("mlock status open");
  while (fgets(line, sizeof(line), status))
    if (sscanf(line, "VmLck: %" SCNu64 " kB", &kib) == 1)
      break;
  if (ferror(status))
    die("mlock status read");
  if (fclose(status))
    die("mlock status close");
  check(kib != UINT64_MAX, "VmLck missing");
  return kib * 1024;
}
static uint64_t ns(void) {
  struct timespec t;
  if (clock_gettime(CLOCK_MONOTONIC, &t))
    die("clock");
  return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}
static void io(int fd, void *p, size_t n, size_t off, int write) {
  while (n) {
    ssize_t k = write ? pwrite(fd, p, n, off) : pread(fd, p, n, off);
    if (k < 0 && errno == EINTR)
      continue;
    if (k <= 0)
      die(write ? "pwrite" : "pread");
    p = (char *)p + k;
    n -= k;
    off += k;
  }
}
static void verify(int fd, const unsigned char *expected, size_t n) {
  unsigned char buf[65536];
  for (size_t p = 0; p < n; p += sizeof(buf)) {
    size_t k = n - p < sizeof(buf) ? n - p : sizeof(buf);
    io(fd, buf, k, p, 0);
    if (memcmp(buf, expected + p, k)) {
      fprintf(stderr, "byte mismatch at chunk %zu\n", p);
      exit(1);
    }
  }
}
static unsigned char *map(int fd, size_t n, int flags) {
  void *p = mmap(NULL, n, PROT_READ | PROT_WRITE, flags, fd, 0);
  if (p == MAP_FAILED)
    die("mmap");
  return p;
}
static void aliases(int fd, unsigned char *a, unsigned char *b,
                    unsigned char *p, unsigned char *want,
                    unsigned char *private_want, size_t n) {
  verify(fd, want, n);
  check(!memcmp(a, want, n) && !memcmp(b, want, n), "shared alias mismatch");
  check(!memcmp(p, private_want, PAGE), "anonymous COW changed");
}
struct interleave {
  int fd;
  unsigned char *a, *b;
  pthread_barrier_t start, done;
};
static void *concurrent_reader(void *opaque) {
  struct interleave *t = opaque;
  unsigned char expected[PAGE], actual[PAGE];
  memset(expected, 'Q', PAGE);
  for (unsigned int round = 0; round < 32; round++) {
    pthread_barrier_wait(&t->start);
    for (unsigned int n = 0; n < 64; n++) {
      io(t->fd, actual, PAGE, 7 * PAGE, 0);
      check(!memcmp(actual, expected, PAGE), "concurrent neighboring read");
      check(!memcmp(t->a + 7 * PAGE, expected, PAGE), "concurrent neighboring alias");
    }
    pthread_barrier_wait(&t->done);
    check(!memcmp(t->a + 6 * PAGE, expected, PAGE) &&
          !memcmp(t->b + 6 * PAGE, expected, PAGE), "published interleaved version");
  }
  return NULL;
}
static void concurrent_ranges(int fd, unsigned char *a, unsigned char *b) {
  struct interleave t = { .fd = fd, .a = a, .b = b };
  pthread_t reader;
  unsigned char bytes[PAGE];
  check(!pthread_barrier_init(&t.start, NULL, 2) &&
        !pthread_barrier_init(&t.done, NULL, 2), "barrier init");
  check(!pthread_create(&reader, NULL, concurrent_reader, &t), "reader create");
  for (unsigned int round = 0; round < 32; round++) {
    pthread_barrier_wait(&t.start);
    memset(bytes, 'R', PAGE);
    io(fd, bytes, PAGE, 6 * PAGE, 1);
    if (fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, 6 * PAGE + 512, 512))
      die("interleaved hole");
    memset(bytes, 'Q', PAGE);
    io(fd, bytes, PAGE, 6 * PAGE, 1);
    if (madvise(a + 6 * PAGE, PAGE, MADV_DONTNEED) ||
        madvise(b + 6 * PAGE, PAGE, MADV_DONTNEED)) die("interleaved invalidation");
    pthread_barrier_wait(&t.done);
  }
  check(!pthread_join(reader, NULL), "reader join");
  pthread_barrier_destroy(&t.start);
  pthread_barrier_destroy(&t.done);
}
static void semantics(int fd, size_t n) {
  check(n == 8 * PAGE, "semantics requires 8 pages");
  unsigned char *want = malloc(n), *a = map(fd, n, MAP_SHARED),
                *b = map(fd, n, MAP_SHARED), *p = map(fd, n, MAP_PRIVATE);
  unsigned char private_want[PAGE], buf[8 * PAGE];
  int native = getenv("IDAX_PROBE_NATIVE") != NULL, pinned_pipe[2];
  check(want != NULL, "malloc");
  memset(want, 'Q', n);
  verify(fd, want, n);
  check(!memcmp(a, want, n) && !memcmp(b, want, n), "initial alias");
  if (!native) {
    uint64_t before_lock = locked_bytes();
    if (mlock(a, PAGE))
      die("ordinary mmap mlock");
    check(locked_bytes() == before_lock + PAGE,
          "ordinary mmap mlock did not lock one page");
    if (munlock(a, PAGE))
      die("ordinary mmap munlock");
    check(locked_bytes() == before_lock, "ordinary mmap lock not released");
  }
  /* A read destination fault reenters the same inode's private COW path. */
  unsigned char *destination = map(fd, n, MAP_PRIVATE);
  io(fd, destination, PAGE, 0, 0);
  check(!memcmp(destination, want, PAGE), "read into faulting file mapping");
  munmap(destination, n);
  memcpy(private_want, want, PAGE);
  private_want[0] = 'P';
  p[0] = 'P';
  concurrent_ranges(fd, a, b);

  /* Exercise metadata updates on the original first shared-to-private write.
   * CAP_FSETID would let a root writer preserve S_ISUID; clear only that
   * effective capability for this write and restore it immediately afterward. */
  struct stat original_mode, metadata_before, metadata_after;
  if (fstat(fd, &original_mode) ||
      fchmod(fd, (original_mode.st_mode & 07777) | S_ISUID))
    die("metadata setuid setup");
  const struct timespec past[2] = {{.tv_sec = 1}, {.tv_sec = 1}};
  if (futimens(fd, past) || fstat(fd, &metadata_before))
    die("metadata timestamp setup");
  check(metadata_before.st_mode & S_ISUID, "setuid bit was not installed");
  struct __user_cap_header_struct cap_header = {
      .version = _LINUX_CAPABILITY_VERSION_3, .pid = 0};
  struct __user_cap_data_struct caps[2];
  if (syscall(SYS_capget, &cap_header, caps))
    die("metadata capget");
  const unsigned int cap_index = CAP_FSETID / 32;
  const uint32_t cap_mask = UINT32_C(1) << (CAP_FSETID % 32);
  const uint32_t effective = caps[cap_index].effective;
  const int dropped_fsetid = (effective & cap_mask) != 0;
  if (dropped_fsetid) {
    caps[cap_index].effective &= ~cap_mask;
    if (syscall(SYS_capset, &cap_header, caps))
      die("metadata drop CAP_FSETID");
  }
  /* chmod/futimens set ctime to now. Cross the coarse clock boundary before
   * checking that the write itself advances ctime again. */
  struct timespec tick, until = metadata_before.st_ctim;
  if (clock_getres(CLOCK_REALTIME_COARSE, &tick))
    die("metadata clock resolution");
  until.tv_sec += 2 * tick.tv_sec;
  until.tv_nsec += 2 * tick.tv_nsec;
  until.tv_sec += until.tv_nsec / 1000000000;
  until.tv_nsec %= 1000000000;
  int sleep_error;
  do {
    sleep_error = clock_nanosleep(CLOCK_REALTIME, TIMER_ABSTIME, &until, NULL);
  } while (sleep_error == EINTR);
  if (sleep_error) {
    errno = sleep_error;
    die("metadata timestamp wait");
  }
  memset(buf, 'R', 77);
  io(fd, buf, 77, PAGE - 17, 1);
  if (fstat(fd, &metadata_after))
    die("metadata after write");
  if (dropped_fsetid) {
    caps[cap_index].effective = effective;
    if (syscall(SYS_capset, &cap_header, caps))
      die("metadata restore CAP_FSETID");
  }
  check(metadata_after.st_mtim.tv_sec > metadata_before.st_mtim.tv_sec ||
            (metadata_after.st_mtim.tv_sec == metadata_before.st_mtim.tv_sec &&
             metadata_after.st_mtim.tv_nsec > metadata_before.st_mtim.tv_nsec),
        "write did not update mtime");
  check(metadata_after.st_ctim.tv_sec > metadata_before.st_ctim.tv_sec ||
            (metadata_after.st_ctim.tv_sec == metadata_before.st_ctim.tv_sec &&
             metadata_after.st_ctim.tv_nsec > metadata_before.st_ctim.tv_nsec),
        "write did not update ctime");
  check(!(metadata_after.st_mode & S_ISUID), "write did not clear setuid");
  if (fchmod(fd, original_mode.st_mode & 07777))
    die("metadata restore mode");
  memset(want + PAGE - 17, 'R', 77);
  aliases(fd, a, b, p, want, private_want, n);
  memset(a + 2 * PAGE + 31, 'S', 119);
  memset(want + 2 * PAGE + 31, 'S', 119);
  aliases(fd, a, b, p, want, private_want, n);

  /* A full-page request enters write_begin before its atomic user copy. */
  unsigned char *user = mmap(NULL, 2 * PAGE, PROT_READ | PROT_WRITE,
                             MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  if (user == MAP_FAILED)
    die("user mmap");
  memset(user, 'U', PAGE);
  if (mprotect(user + PAGE, PAGE, PROT_NONE))
    die("user mprotect");
  errno = 0;
  ssize_t copied = pwrite(fd, user + PAGE, PAGE, 3 * PAGE);
  check(copied == -1 && errno == EFAULT, "full-page EFAULT result");
  aliases(fd, a, b, p, want, private_want, n);
  const size_t prefix = 137;
  copied = pwrite(fd, user + PAGE - prefix, PAGE, 4 * PAGE);
  check(copied == (ssize_t)prefix, "cross-user-page short write result");
  memset(want + 4 * PAGE, 'U', prefix);
  aliases(fd, a, b, p, want, private_want, n);
  if (munmap(user, 2 * PAGE))
    die("user munmap");

  /* vmsplice keeps a GUP reference to the original read-only source page.
   * Native conversion must preserve those source bytes while installing a
   * new ordinary folio. Ordinary ext4 shares its mutable folio with the pipe;
   * its control case writes another page and releases the reference first. */
  if (pipe(pinned_pipe))
    die("pinned pipe");
  struct iovec source = {.iov_base = a + 5 * PAGE, .iov_len = PAGE};
  check(vmsplice(pinned_pipe[1], &source, 1, 0) == PAGE, "vmsplice reference");
  size_t pinned_write = (native ? 5 : 6) * PAGE;
  memset(buf, 'W', PAGE);
  io(fd, buf, PAGE, pinned_write, 1);
  memset(want + pinned_write, 'W', PAGE);
  aliases(fd, a, b, p, want, private_want, n);
  if (!native) {
    check(read(pinned_pipe[0], buf, PAGE) == PAGE, "control pinned read");
    memset(buf + PAGE, 'Q', PAGE);
    check(!memcmp(buf, buf + PAGE, PAGE), "control pinned bytes");
    close(pinned_pipe[0]);
    close(pinned_pipe[1]);
  }
  if (msync(a, n, MS_SYNC) || fsync(fd))
    die("first sync");
  memset(a + 2 * PAGE + 31, 'T', 119);
  memset(want + 2 * PAGE + 31, 'T', 119);
  if (fsync(fd))
    die("redirty fsync");
  aliases(fd, a, b, p, want, private_want, n);
  if (ftruncate(fd, 2 * PAGE + 123) || ftruncate(fd, n))
    die("truncate");
  memset(want + 2 * PAGE + 123, 0, n - (2 * PAGE + 123));
  aliases(fd, a, b, p, want, private_want, n);
  if (native) {
    /* Truncation has also removed the remaining source entries. The pipe
     * still owns its old source reference until the read and close below. */
    check(read(pinned_pipe[0], buf, PAGE) == PAGE, "native pinned read");
    memset(buf + PAGE, 'Q', PAGE);
    check(!memcmp(buf, buf + PAGE, PAGE), "native pinned source bytes");
    close(pinned_pipe[0]);
    close(pinned_pipe[1]);
    aliases(fd, a, b, p, want, private_want, n);
  }
  memset(buf, 'V', 6 * PAGE);
  io(fd, buf, 6 * PAGE, PAGE, 1);
  memset(want + PAGE, 'V', 6 * PAGE);
  if (fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, 2 * PAGE + 37,
                2 * PAGE + 91))
    die("hole");
  memset(want + 2 * PAGE + 37, 0, 2 * PAGE + 91);
  aliases(fd, a, b, p, want, private_want, n);
  if (fsync(fd) || madvise(a, n, MADV_DONTNEED) || madvise(b, n, MADV_DONTNEED))
    die("discard");
  int e = posix_fadvise(fd, 0, n, POSIX_FADV_DONTNEED);
  if (e) {
    errno = e;
    die("fadvise");
  }
  unsigned char resident[8];
  if (mincore(a, n, resident))
    die("mincore after discard");
  for (size_t i = 0; i < n / PAGE; i++)
    check(!(resident[i] & 1), "file page remained resident after discard");
  aliases(fd, a, b, p, want, private_want, n);
  /* splice must resolve the same active-upper bytes after cache eviction. */
  int pipefd[2];
  if (pipe(pipefd))
    die("pipe");
  loff_t off = 0;
  for (size_t pos = 0; pos < n; pos += PAGE) {
    ssize_t k = splice(fd, &off, pipefd[1], NULL, PAGE, 0);
    check(k == PAGE, "splice");
    check(read(pipefd[0], buf, PAGE) == PAGE, "pipe read");
    check(!memcmp(buf, want + pos, PAGE), "splice bytes");
  }
  close(pipefd[0]);
  close(pipefd[1]);
  munmap(a, n);
  munmap(b, n);
  munmap(p, n);
  free(want);
  printf("{\"bytes_ok\":true,\"aliases\":2,\"private_cow\":true,\"partial_"
         "write\":true,\"mtime_updated\":true,\"ctime_updated\":true,"
         "\"suid_cleared\":true,\"fsetid_temporarily_dropped\":%s,"
         "\"mlock_checked\":%s,\"mlock_locked_bytes\":%u,"
         "\"full_page_efault\":true,\"short_write_bytes\":%zu,"
         "\"pinned_reference\":true,\"pinned_native_conversion\":%s,"
         "\"redirty_fsync\":true,\"truncate_hole\":true,\"reclaimed_pages\":8,"
         "\"discard_reread\":true,\"splice\":true,\"interleaved_versions\":32}\n",
         dropped_fsetid ? "true" : "false", native ? "false" : "true",
         native ? 0U : PAGE, prefix, native ? "true" : "false");
}
int main(int argc, char **argv) {
  check(argc == 3, "native-cache-probe FILE plain|mmap|store|semantics");
  cpu_set_t set;
  CPU_ZERO(&set);
  CPU_SET(0, &set);
  if (getenv("IDAX_PROBE_PIN") && sched_setaffinity(0, sizeof(set), &set))
    die("affinity");
  int fd = open(argv[1], O_RDWR);
  if (fd < 0)
    die("open");
  struct stat st;
  if (fstat(fd, &st))
    die("stat");
  size_t n = st.st_size;
  if (!strcmp(argv[2], "semantics")) {
    semantics(fd, n);
    close(fd);
    return 0;
  }
  check(n > 0 && n % PAGE == 0, "aligned fixture required");
  int mapped = strcmp(argv[2], "plain") != 0, store = !strcmp(argv[2], "store");
  int diagnostic = getenv("IDAX_PROBE_HOST_DIAGNOSTIC") != NULL;
  check(!strcmp(argv[2], "plain") || !strcmp(argv[2], "mmap") || store,
        "unknown mode");
  unsigned char *want = malloc(n), *samples = malloc(n / PAGE),
                *a = mapped ? map(fd, n, MAP_SHARED) : NULL, buf[PAGE];
  check(want && samples, "malloc");
  memset(want, 'Q', n);
  memset(samples, 0, n / PAGE);
  verify(fd, want, n);
  if (a)
    check(!memcmp(a, want, n), "prefault bytes");
  struct rusage before, after;
  if (diagnostic)
    diagnostic_pause("READY");
  getrusage(RUSAGE_SELF, &before);
  uint64_t t = ns();
  memset(buf, 'R', PAGE);
  for (size_t p = 0; p < n; p += PAGE) {
    if (store)
      memcpy(a + p, buf, PAGE);
    else
      io(fd, buf, PAGE, p, 1);
  }
  uint64_t first = ns() - t;
  t = ns();
  for (size_t p = 0; p < n; p += PAGE) {
    if (a)
      samples[p / PAGE] = *(volatile unsigned char *)(a + p);
    else {
      io(fd, buf, PAGE, p, 0);
      samples[p / PAGE] = buf[0];
    }
  }
  uint64_t revisit = ns() - t;
  getrusage(RUSAGE_SELF, &after);
  if (diagnostic)
    diagnostic_pause("FIRST_DONE");
  memset(want, 'R', n);
  verify(fd, want, n);
  for (size_t p = 0; p < n / PAGE; p++)
    check(samples[p] == 'R', "revisit byte");
  if (a)
    check(!memcmp(a, want, n), "alias after pwrite");
  memset(buf, 'S', PAGE);
  t = ns();
  for (size_t p = 0; p < n; p += PAGE) {
    if (store)
      memcpy(a + p, buf, PAGE);
    else
      io(fd, buf, PAGE, p, 1);
  }
  uint64_t repeat = ns() - t;
  memset(want, 'S', n);
  verify(fd, want, n);
  if (a)
    check(!memcmp(a, want, n), "repeat alias");
  t = ns();
  if (fsync(fd))
    die("fsync");
  uint64_t sync = ns() - t;
  printf(
      "{\"bytes_ok\":true,\"bytes\":%zu,\"mode\":\"%s\",\"first_ns\":%" PRIu64
      ",\"revisit_ns\":%" PRIu64 ",\"first_revisit_ns\":%" PRIu64
      ",\"repeat_ns\":%" PRIu64 ",\"fsync_ns\":%" PRIu64
      ",\"minor_faults\":%ld,\"major_faults\":%ld}\n",
      n, argv[2], first, revisit, first + revisit, repeat, sync,
      after.ru_minflt - before.ru_minflt, after.ru_majflt - before.ru_majflt);
  if (a)
    munmap(a, n);
  free(samples);
  free(want);
  close(fd);
  return 0;
}
