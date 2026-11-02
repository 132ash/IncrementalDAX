/* Batched read copy faults, same-file destinations, and page-atomic writers. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/uio.h>
#include <unistd.h>

enum { PAGE=4096, BYTES=2*1024*1024, BATCH=64*1024 };
static int fd;
static atomic_int start, done;
static unsigned char *expected;
static void reset(void) { assert(pwrite(fd, expected, BYTES, 0) == BYTES && !fsync(fd)); }
static void copies(void) {
    unsigned char *buf=mmap(NULL, BYTES, PROT_READ|PROT_WRITE, MAP_ANONYMOUS|MAP_PRIVATE, -1, 0); assert(buf!=MAP_FAILED);
    assert(pread(fd,buf,1024*1024+123,17)==1024*1024+123);
    assert(!memcmp(buf,expected+17,1024*1024+123));
    assert(!mprotect(buf+BATCH,PAGE,PROT_NONE));
    assert(pread(fd,buf,2*BATCH,31)==BATCH && !memcmp(buf,expected+31,BATCH));
    errno=0; assert(pread(fd,buf+BATCH,PAGE,0)==-1 && errno==EFAULT);
    assert(!mprotect(buf+BATCH,PAGE,PROT_READ|PROT_WRITE));
    assert(!madvise(buf,BYTES,MADV_DONTNEED));
    struct iovec v[]={{buf,17},{buf+PAGE,BATCH-17},{buf+2*BATCH,BATCH+23}};
    assert(preadv(fd,v,3,13)==2*BATCH+23);
    assert(!memcmp(buf,expected+13,17));
    assert(!memcmp(buf+PAGE,expected+30,BATCH-17));
    assert(!memcmp(buf+2*BATCH,expected+13+BATCH,BATCH+23));
    assert(pread(fd,buf,2*BATCH,BYTES-29)==29 && !memcmp(buf,expected+BYTES-29,29));
    assert(pread(fd,buf,PAGE,BYTES)==0);
    assert(!munmap(buf,BYTES));
}
static void aliases(void) {
    /* The destination faults on the same inode, in a disjoint file range. */
    unsigned char *map=mmap(NULL,1024*1024,PROT_READ|PROT_WRITE,MAP_SHARED,fd,1024*1024); assert(map!=MAP_FAILED);
    assert(pread(fd,map,512*1024,0)==512*1024);
    assert(!memcmp(map,expected,512*1024));
    unsigned char check[BATCH];
    for(unsigned at=0;at<512*1024;at+=BATCH) {
        assert(pread(fd,check,BATCH,1024*1024+at)==BATCH);
        assert(!memcmp(check,expected+at,BATCH));
    }
    assert(!munmap(map,1024*1024)); reset();
    /* Within one physical page the read keeps a source snapshot. */
    map=mmap(NULL,PAGE,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0); assert(map!=MAP_FAILED);
    assert(pread(fd,map+17,PAGE-17,0)==PAGE-17);
    assert(!memcmp(map+17,expected,PAGE-17));
    assert(!munmap(map,PAGE)); reset();
}
static void *writer(void *unused) {
    (void)unused; uint64_t page[PAGE/8];
    while(!atomic_load_explicit(&start,memory_order_acquire)) sched_yield();
    for(unsigned i=1;i<=8192;i++) {
        for(unsigned w=0;w<PAGE/8;w++) page[w]=i;
        assert(pwrite(fd,page,PAGE,(off_t)(i%64)*PAGE)==PAGE);
    }
    atomic_store_explicit(&done,1,memory_order_release); return NULL;
}
static void concurrent(void) {
    uint64_t page[PAGE/8]={0},buf[BATCH/8];
    for(unsigned p=0;p<64;p++) assert(pwrite(fd,page,PAGE,(off_t)p*PAGE)==PAGE);
    pthread_t thread; assert(!pthread_create(&thread,NULL,writer,NULL));
    atomic_store_explicit(&start,1,memory_order_release);
    unsigned reads=0, overlapping=0;
    do {
        assert(pread(fd,buf,BATCH,(off_t)(reads%4)*BATCH)==BATCH);
        for(unsigned p=0;p<BATCH/PAGE;p++) for(unsigned w=1;w<PAGE/8;w++) assert(buf[p*PAGE/8+w]==buf[p*PAGE/8]);
        overlapping+=!atomic_load_explicit(&done,memory_order_acquire); reads++;
    } while(!atomic_load_explicit(&done,memory_order_acquire)||reads<1024);
    assert(overlapping && !pthread_join(thread,NULL));
    printf("{\"test\":\"read_page_atomicity\",\"read_requests\":%u,\"overlapping_reads\":%u,\"page_writes\":8192,\"verified\":true}\n",reads,overlapping);
}
int main(int argc,char **argv) {
    assert(argc==2); char path[4096]; snprintf(path,sizeof(path),"%s/p09-read-semantics",argv[1]);
    fd=open(path,O_CREAT|O_EXCL|O_RDWR,0600); assert(fd>=0);
    expected=malloc(BYTES); assert(expected);
    for(unsigned i=0;i<BYTES;i++) expected[i]=(i*37+i/PAGE*13)%251;
    reset(); copies(); aliases(); concurrent();
    assert(!fsync(fd) && !close(fd) && !unlink(path)); free(expected);
    puts("{\"test\":\"read_semantics\",\"large_demand_fault\":true,\"short_copy\":true,\"efault\":true,\"iovec\":true,\"eof\":true,\"same_inode_destination\":true,\"single_page_overlap\":true,\"verified\":true}");
    return 0;
}
