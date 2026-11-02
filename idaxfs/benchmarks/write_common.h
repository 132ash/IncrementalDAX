/* Shared page-token and complete-content oracle helpers for write probes. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include "uapi.h"

enum { PAGE=4096, SEQ_PAGES=16, MAX_THREADS=16, MAX_FILES=8, SAMPLE=64 };
static int fds[MAX_FILES], files, cpus, control=-1, view;
static unsigned pages, case_id;
static uint32_t *versions;
static _Atomic uint32_t *generations;
static pthread_barrier_t gate;
struct p08_stats { uint32_t id,reserved; uint64_t resident_pages,resident_limit,peak_resident_pages,changed_pages,dirty_pages,mmap_retained_pages,evictions,reloads,pressure_write_pages,file_entries,file_chunks,state_chunks,cache_metadata_bytes,private_metadata_bytes; };
static struct p08_stats stats(const char *stage) {
    struct p08_stats s={.id=(unsigned)view};
    if(control<0) return s;
    if(ioctl(control,_IOWR('I',16,struct p08_stats),&s)) { assert(errno==ENOTTY||errno==EINVAL); return (struct p08_stats){0}; }
    assert(s.resident_pages<=s.resident_limit&&s.peak_resident_pages<=s.resident_limit);
    printf("{\"test\":\"cache_stats\",\"stage\":\"%s\",\"resident_pages\":%llu,\"resident_limit\":%llu,\"peak_resident_pages\":%llu,\"changed_pages\":%llu,\"dirty_pages\":%llu,\"mmap_retained_pages\":%llu,\"evictions\":%llu,\"reloads\":%llu,\"pressure_write_pages\":%llu,\"file_entries\":%llu,\"file_chunks\":%llu,\"state_chunks\":%llu,\"cache_metadata_bytes\":%llu,\"private_metadata_bytes\":%llu}\n",stage,(unsigned long long)s.resident_pages,(unsigned long long)s.resident_limit,(unsigned long long)s.peak_resident_pages,(unsigned long long)s.changed_pages,(unsigned long long)s.dirty_pages,(unsigned long long)s.mmap_retained_pages,(unsigned long long)s.evictions,(unsigned long long)s.reloads,(unsigned long long)s.pressure_write_pages,(unsigned long long)s.file_entries,(unsigned long long)s.file_chunks,(unsigned long long)s.state_chunks,(unsigned long long)s.cache_metadata_bytes,(unsigned long long)s.private_metadata_bytes);
    return s;
}
static double now(void) { struct timespec t; assert(!clock_gettime(CLOCK_MONOTONIC_RAW,&t)); return t.tv_sec*1e3+t.tv_nsec/1e6; }
static double tvms(struct timeval t) { return t.tv_sec*1e3+t.tv_usec/1e3; }
static uint64_t token(unsigned file,unsigned page,unsigned version) { assert(page<(1U<<24)&&version<(1U<<24)); return (UINT64_C(0xA5)<<56)|((uint64_t)file<<48)|((uint64_t)page<<24)|version; }
static void fill(uint64_t *buf,unsigned file,unsigned page,unsigned version,unsigned count) {
    for(unsigned p=0;p<count;p++) { uint64_t value=token(file,page+p,version); for(unsigned w=0;w<PAGE/8;w++) buf[p*PAGE/8+w]=value; }
}
static void check(const uint64_t *buf,unsigned file,unsigned page,unsigned version,unsigned count) {
    for(unsigned p=0;p<count;p++) { uint64_t value=token(file,page+p,version); for(unsigned w=0;w<PAGE/8;w++) assert(buf[p*PAGE/8+w]==value); }
}
static int cmp(const void *a,const void *b) { double x=*(const double*)a,y=*(const double*)b; return (x>y)-(x<y); }
static void status(const char *stage) {
    if(control<0) return;
    struct idax_page_status s={.id=(unsigned)view}; assert(!ioctl(control,IDAX_PAGE_STATUS,&s));
    printf("{\"test\":\"resident_stage\",\"stage\":\"%s\",\"private_pages\":%llu,\"capacity_pages\":%llu,\"read_bytes\":%llu,\"write_bytes\":%llu,\"flushes\":%llu,\"error\":%d}\n",stage,(unsigned long long)s.private_pages,(unsigned long long)s.capacity_pages,(unsigned long long)s.read_bytes,(unsigned long long)s.write_bytes,(unsigned long long)s.flushes,s.error);
    assert(!s.error); (void)stats(stage); fflush(stdout);
}
static void initialize(unsigned version) {
    uint64_t buf[SEQ_PAGES*PAGE/8];
    for(int f=0;f<files;f++) {
        for(unsigned p=0;p<pages;p+=SEQ_PAGES) { fill(buf,f,p,version,SEQ_PAGES); assert(pwrite(fds[f],buf,sizeof(buf),(off_t)p*PAGE)==sizeof(buf)); for(unsigned j=0;j<SEQ_PAGES;j++) versions[f*pages+p+j]=version; }
        assert(!fsync(fds[f]));
    }
}
static void verify_all(const char *name,int random) {
    uint64_t buf[SEQ_PAGES*PAGE/8]; double start=now(); unsigned count=random?1:SEQ_PAGES;
    for(int f=0;f<files;f++) for(unsigned unit=0;unit<pages/count;unit++) {
        unsigned p=(random?(unit*37)%pages:unit*count);
        assert(pread(fds[f],buf,count*PAGE,(off_t)p*PAGE)==(ssize_t)(count*PAGE));
        for(unsigned j=0;j<count;j++) check(buf+j*PAGE/8,f,p+j,versions[f*pages+p+j],1);
    }
    printf("{\"test\":\"full_verify\",\"stage\":\"%s\",\"random\":%s,\"pages\":%u,\"bytes\":%llu,\"ms\":%.6f,\"verified\":true}\n",name,random?"true":"false",files*pages,(unsigned long long)files*pages*PAGE,now()-start); fflush(stdout);
}
struct visibility { atomic_uint published, acknowledged; unsigned iterations; };
static void *visible_writer(void *arg) {
    struct visibility *s=arg; uint64_t buf[PAGE/8];
    cpu_set_t set; CPU_ZERO(&set); CPU_SET(1,&set); assert(!pthread_setaffinity_np(pthread_self(),sizeof(set),&set));
    for(unsigned i=1;i<=s->iterations;i++) {
        while(atomic_load_explicit(&s->acknowledged,memory_order_acquire)!=i-1) sched_yield();
        unsigned page=(i*37)%pages,version=0x700000+i;
        fill(buf,0,page,version,1); assert(pwrite(fds[0],buf,PAGE,(off_t)page*PAGE)==PAGE); versions[page]=version;
        atomic_store_explicit(&s->published,i,memory_order_release);
    }
    return NULL;
}
static void visibility(void) {
    struct visibility s={.published=0,.acknowledged=0,.iterations=4096}; pthread_t writer; uint64_t buf[PAGE/8]; double start=now(); assert(!pthread_create(&writer,NULL,visible_writer,&s));
    for(unsigned i=1;i<=s.iterations;i++) {
        while(atomic_load_explicit(&s.published,memory_order_acquire)!=i) sched_yield();
        unsigned page=(i*37)%pages; assert(pread(fds[0],buf,PAGE,(off_t)page*PAGE)==PAGE); check(buf,0,page,0x700000+i,1);
        atomic_store_explicit(&s.acknowledged,i,memory_order_release);
    }
    assert(!pthread_join(writer,NULL)); printf("{\"test\":\"visible_after_completion\",\"records\":%u,\"ms\":%.6f,\"verified\":true}\n",s.iterations,now()-start); fflush(stdout);
}
