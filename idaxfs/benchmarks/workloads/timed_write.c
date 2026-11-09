/* Round 11: timed lane-owned writes, explicit windows, bounded page tokens. */
#include "write_common.h"
#include "io_boundary.h"
#ifdef P11_PROFILE
#include "profile.h"
#endif

enum { TIMED_SAMPLES = 32768 };
static double timed_seconds;
static unsigned window_kib;
static unsigned sync_cycles;

static void writeback_stats(const char *stage, unsigned threads) {
    if (control < 0) return;
    struct idax_writeback_stats s = {.id=(unsigned)view};
    assert(!ioctl(control, IDAX_WRITEBACK_STATS, &s));
    printf("{\"test\":\"writeback_stages\",\"stage\":\"%s\",\"threads\":%u,\"flushes\":%llu,\"flush_ns\":%llu,\"wrprotect_ns\":%llu,\"sources\":[", stage, threads, s.flushes, s.flush_ns, s.wrprotect_ns);
    for (unsigned i=0; i<IDAX_WB_SOURCES; i++) {
        struct idax_writeback_source *p=&s.source[i];
        printf("%s{\"rounds\":%llu,\"pages\":%llu,\"wait_ns\":%llu,\"work_ns\":%llu,\"snapshot_ns\":%llu,\"submit_ns\":%llu,\"bio_wait_ns\":%llu}", i ? "," : "", p->rounds, p->completed_pages, p->wait_ns, p->work_ns, p->snapshot_ns, p->submit_ns, p->bio_wait_ns);
    }
    puts("]}");
}
static unsigned timed_version(uint64_t iteration) {
    return 2 + ((uint64_t)case_id * 65536 + iteration) % ((1U << 24) - 2);
}
struct timed_worker {
    unsigned id, threads, mode, count, samples, sync_samples;
    uint64_t operations, reads, writes, verified, overlapped, syncs, sampled_reads, sampled_writes;
    double *latency, *sync_latency;
};
static void save_sample(double *values, unsigned *count, uint64_t seen, double value) {
    /* Deterministic reservoir: the samples cover long fsync runs as well. */
    if (*count < TIMED_SAMPLES) values[(*count)++] = value;
    else {
        uint64_t mixed = seen * UINT64_C(0x9e3779b97f4a7c15);
        mixed ^= mixed >> 30; mixed *= UINT64_C(0xbf58476d1ce4e5b9);
        mixed ^= mixed >> 27; mixed *= UINT64_C(0x94d049bb133111eb);
        mixed ^= mixed >> 31;
        uint64_t slot = mixed % seen;
        if (slot < TIMED_SAMPLES) values[slot] = value;
    }
}
static void *timed_worker(void *arg) {
    struct timed_worker *w = arg; cpu_set_t set; CPU_ZERO(&set); CPU_SET(w->id % cpus,&set);
    assert(!pthread_setaffinity_np(pthread_self(), sizeof(set), &set));
    uint64_t buf[SEQ_PAGES*PAGE/8]; memset(buf,0,sizeof(buf));
    unsigned file = w->mode == 4 ? 0 : w->id % files, lane=0, lanes=1;
    if (w->mode == 4) { lane=w->id; lanes=w->threads; }
    if (w->mode == 5 || w->mode == 6 || w->mode == 8 || w->mode == 9) { lane=w->id/files; lanes=(w->threads+files-1-file)/files; }
    if (w->mode == 7) { unsigned pair=w->id/2,pairs=(w->threads+1)/2; file=pair%files; lane=pair/files; lanes=(pairs+files-1-file)/files; }
    unsigned units=pages/w->count/lanes;
    if (window_kib) {
        unsigned requested=window_kib*1024U/(w->count*PAGE);
        assert(requested && requested<=units); units=requested;
    }
    assert(units);
    /* Warm the instruction path and this lane without changing the oracle. */
    double until=now()+250;
    for (unsigned i=0; now()<until; i++) assert(pread(fds[file],buf,w->count*PAGE,(off_t)(lane*units+i%units)*w->count*PAGE)==(ssize_t)(w->count*PAGE));
    int b=pthread_barrier_wait(&gate); assert(!b || b==PTHREAD_BARRIER_SERIAL_THREAD);
    b=pthread_barrier_wait(&gate); assert(!b || b==PTHREAD_BARRIER_SERIAL_THREAD);
    double deadline=now()+timed_seconds*1000;
    for (uint64_t i=0;;i++) {
        unsigned u=w->mode==6 ? i%units : (i*37)%units;
        unsigned page=(lane*units+u)*w->count,index=file*pages+page;
        int writing=w->mode==9 ? !(i&1) : (w->mode!=7 || (w->threads==1 ? !(i&1) : !(w->id&1)));
        unsigned version=timed_version(i);
        assert(version<(1U<<24));
        if (writing) fill(buf,file,page,version,w->count);
        unsigned previous=0,current=0;
        if (w->mode==7) {
            if (writing) atomic_store_explicit(&generations[index],2*i+1,memory_order_seq_cst);
            else previous=atomic_load_explicit(&generations[index],memory_order_seq_cst);
        }
        /* Alternating workloads must sample both parities. Sampling only
         * i % 64 == 0 would measure writes exclusively in a 50/50 workload. */
        int alternating = w->mode==9 || (w->mode==7 && w->threads==1);
        int sample = alternating ? i%SAMPLE == ((i/SAMPLE)&1) : !(i%SAMPLE);
        double start=sample ? now() : 0;
        ssize_t n=writing ? pwrite(fds[file],buf,w->count*PAGE,(off_t)page*PAGE) : pread(fds[file],buf,w->count*PAGE,(off_t)page*PAGE);
        assert(n==(ssize_t)(w->count*PAGE));
        if (w->mode==7) {
            if (writing) atomic_store_explicit(&generations[index],2*i+2,memory_order_seq_cst);
            else current=atomic_load_explicit(&generations[index],memory_order_seq_cst);
        }
        if (sample) {
            save_sample(w->latency,&w->samples,i/SAMPLE+1,(now()-start)*1000);
            if (writing) w->sampled_writes++; else w->sampled_reads++;
        }
        w->operations++;
        if (writing) {
            w->writes++;
            for (unsigned j=0;j<w->count;j++) versions[index+j]=version;
            if (w->mode==8 && !(w->writes%1024)) {
                double sync=now(); assert(!fsync(fds[file]));
                w->syncs++; save_sample(w->sync_latency,&w->sync_samples,w->syncs,(now()-sync)*1000);
            }
        } else {
            w->reads++;
            if ((previous&1) || previous!=current) w->overlapped++;
            else {
                unsigned value=w->mode==9 ? versions[index] : (current ? timed_version(current/2-1) : 1);
                check(buf,file,page,value,1); w->verified++;
            }
        }
        if (sync_cycles && w->mode==8) {
            if (w->syncs == sync_cycles/w->threads) break;
        } else if ((w->mode==9 ? !((i+1)%64) : !(i%64)) && now()>=deadline) break;
    }
    return NULL;
}
static void timed_bench(unsigned mode,unsigned threads) {
    static const char *names[]={"write_same_random_4k","write_many_random_4k","write_many_seq_64k","mixed_paired_4k","concurrent_fsync","mixed_50_50_4k"};
    unsigned count=mode==6 ? SEQ_PAGES : 1; case_id++;
    if (sync_cycles && mode==8) {
        assert(!(sync_cycles%threads));
        initialize(1);
    }
    if (mode==7 || mode==9) { initialize(1); for(unsigned i=0;i<(unsigned)files*pages;i++) atomic_store(&generations[i],0); }
    pthread_t ids[MAX_THREADS]; struct timed_worker ws[MAX_THREADS]={0};
    assert(!pthread_barrier_init(&gate,NULL,threads+1));
    for(unsigned t=0;t<threads;t++) {
        ws[t]=(struct timed_worker){.id=t,.threads=threads,.mode=mode,.count=count};
        ws[t].latency=malloc(TIMED_SAMPLES*sizeof(double)); ws[t].sync_latency=malloc(TIMED_SAMPLES*sizeof(double));
        assert(ws[t].latency && ws[t].sync_latency && !pthread_create(&ids[t],NULL,timed_worker,&ws[t]));
    }
    int b=pthread_barrier_wait(&gate); assert(!b || b==PTHREAD_BARRIER_SERIAL_THREAD);
    writeback_stats("before", threads);
    io_boundary("begin", names[mode-4], threads, count*PAGE);
#ifdef P11_PROFILE
    p11_profile_start(names[mode-4], threads, count*PAGE);
#endif
    struct rusage before,after; assert(!getrusage(RUSAGE_SELF,&before)); double start=now();
    b=pthread_barrier_wait(&gate); assert(!b || b==PTHREAD_BARRIER_SERIAL_THREAD);
    for(unsigned t=0;t<threads;t++) assert(!pthread_join(ids[t],NULL));
    double elapsed=now()-start; assert(!getrusage(RUSAGE_SELF,&after) && !pthread_barrier_destroy(&gate));
    io_boundary("end", names[mode-4], threads, count*PAGE);
    writeback_stats("after", threads);
#ifdef P11_PROFILE
    p11_profile_stop();
#endif
    uint64_t operations=0,reads=0,writes=0,verified=0,overlapped=0,syncs=0,sampled_reads=0,sampled_writes=0; unsigned samples=0,sync_samples=0;
    for(unsigned t=0;t<threads;t++) { operations+=ws[t].operations; reads+=ws[t].reads; writes+=ws[t].writes; verified+=ws[t].verified; overlapped+=ws[t].overlapped; syncs+=ws[t].syncs; sampled_reads+=ws[t].sampled_reads; sampled_writes+=ws[t].sampled_writes; samples+=ws[t].samples; sync_samples+=ws[t].sync_samples; }
    double *latency=malloc(samples*sizeof(double)),*sync_latency=malloc((sync_samples ? sync_samples : 1)*sizeof(double)); assert(latency && sync_latency);
    unsigned at=0,sat=0;
    for(unsigned t=0;t<threads;t++) { memcpy(latency+at,ws[t].latency,ws[t].samples*sizeof(double)); at+=ws[t].samples; memcpy(sync_latency+sat,ws[t].sync_latency,ws[t].sync_samples*sizeof(double)); sat+=ws[t].sync_samples; free(ws[t].latency); free(ws[t].sync_latency); }
    qsort(latency,samples,sizeof(double),cmp); qsort(sync_latency,sync_samples,sizeof(double),cmp);
    double user=tvms(after.ru_utime)-tvms(before.ru_utime),sys=tvms(after.ru_stime)-tvms(before.ru_stime);
    printf("{\"test\":\"%s\",\"threads\":%u,\"io_bytes\":%u,\"operations\":%llu,\"read_operations\":%llu,\"write_operations\":%llu,\"bytes\":%llu,\"seconds\":%.6f,\"iops\":%.3f,\"mib_s\":%.3f,\"p50_us\":%.3f,\"p95_us\":%.3f,\"p99_us\":%.3f,\"samples\":%u,\"user_seconds\":%.6f,\"sys_seconds\":%.6f,\"cpu_ns_per_byte\":%.6f,\"verified_reads\":%llu,\"overlapped_reads\":%llu,\"latency_sampling_version\":2,\"sampled_read_operations\":%llu,\"sampled_write_operations\":%llu,\"fsync_calls\":%llu,\"fsync_samples\":%u,\"fsync_p50_us\":%.3f,\"fsync_p95_us\":%.3f,\"fsync_p99_us\":%.3f,\"verified\":true}\n",
           names[mode-4],threads,count*PAGE,(unsigned long long)operations,(unsigned long long)reads,(unsigned long long)writes,
           (unsigned long long)operations*count*PAGE,elapsed/1000,operations*1000.0/elapsed,(double)operations*count*PAGE/1048576/(elapsed/1000),
           latency[samples/2],latency[samples*95/100],latency[samples*99/100],samples,user/1000,sys/1000,(user+sys)*1e6/operations/(count*PAGE),
           (unsigned long long)verified,(unsigned long long)overlapped,(unsigned long long)sampled_reads,(unsigned long long)sampled_writes,(unsigned long long)syncs,sync_samples,
           sync_samples ? sync_latency[sync_samples/2] : 0,sync_samples ? sync_latency[sync_samples*95/100] : 0,
           sync_samples ? sync_latency[sync_samples*99/100] : 0);
    fflush(stdout); free(latency); free(sync_latency);
    verify_all(names[mode-4],0);
    double sync_start=now();
    for(int f=0;f<files;f++) assert(!fsync(fds[f]));
    printf("{\"test\":\"post_case_sync\",\"stage\":\"%s\",\"threads\":%u,\"ms\":%.6f}\n",names[mode-4],threads,now()-sync_start);
    status(names[mode-4]);
}
int main(int argc,char **argv) {
    assert(argc==9 || argc==10); sync_cycles=argc==10 ? atoi(argv[9]) : 0;
    window_kib=strtoul(argv[8],NULL,10); assert(!window_kib || !(window_kib%4)); unsigned mib=atoi(argv[2]); files=atoi(argv[3]); timed_seconds=atof(argv[5]); view=atoi(argv[6]);
    assert(files>0 && files<=MAX_FILES && !(mib%files) && mib/files>=64 && timed_seconds>0);
    pages=mib*256/files; assert(!(pages&(pages-1))); cpus=sysconf(_SC_NPROCESSORS_ONLN);
    versions=calloc((size_t)files*pages,sizeof(*versions)); generations=calloc((size_t)files*pages,sizeof(*generations)); assert(versions && generations);
    if(view>=0) { control=open("/dev/idax-control",O_RDWR); assert(control>=0); }
    for(int f=0;f<files;f++) { char path[4096]; snprintf(path,sizeof(path),"%s/p08-data-%d",argv[1],f); fds[f]=open(path,O_RDWR); assert(fds[f]>=0); }
    unsigned threads[MAX_THREADS],nt=0,modes[6],nm=0; char *save,*part;
    for(part=strtok_r(argv[4],",",&save);part;part=strtok_r(NULL,",",&save)) { assert(nt<MAX_THREADS); threads[nt]=atoi(part); assert(threads[nt]>0 && threads[nt]<=MAX_THREADS); nt++; }
    for(part=strtok_r(argv[7],",",&save);part;part=strtok_r(NULL,",",&save)) { assert(nm<6); modes[nm]=atoi(part); assert(modes[nm]>=4 && modes[nm]<=9); nm++; }
    assert(nt && nm); initialize(1); verify_all("prepared",0); status("initial");
    for(unsigned m=0;m<nm;m++) for(unsigned t=0;t<nt;t++) timed_bench(modes[m],threads[t]);
    visibility(); for(int f=0;f<files;f++) assert(!fsync(fds[f])); verify_all("final",0); status("final");
    FILE *oracle=fopen("/run/p08-expected.bin","wb"); assert(oracle);
    assert(fwrite(versions,sizeof(*versions),(size_t)files*pages,oracle)==(size_t)files*pages && !fclose(oracle));
    for(int f=0;f<files;f++) assert(!close(fds[f]));
    if(control>=0) assert(!close(control));
    free(versions); free(generations); return 0;
}
