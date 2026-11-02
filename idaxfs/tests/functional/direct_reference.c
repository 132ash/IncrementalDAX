/* Native ext4 shared-i_rwsem DIO overwrites for timestamp-race attribution. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
static int fd;
static pthread_barrier_t gate;
static void *write_lane(void *arg) {
    unsigned lane=(uintptr_t)arg;
    uint64_t *bytes;assert(!posix_memalign((void **)&bytes,4096,4096));
    int b=pthread_barrier_wait(&gate);assert(!b||b==PTHREAD_BARRIER_SERIAL_THREAD);
    for(unsigned turn=0;turn<8192;turn++) {
        for(unsigned j=0;j<512;j++)bytes[j]=((uint64_t)lane<<32)|turn;
        assert(pwrite(fd,bytes,4096,lane*4096)==4096);
    }
    free(bytes);return NULL;
}
int main(int argc,char **argv) {
    assert(argc==2);char path[4096];snprintf(path,sizeof(path),"%s/direct-reference",argv[1]);
    fd=open(path,O_CREAT|O_EXCL|O_RDWR|O_DIRECT,0600);assert(fd>=0);
    void *zero;assert(!posix_memalign(&zero,4096,65536));
    for(unsigned i=0;i<65536;i++)((char *)zero)[i]=0;
    assert(write(fd,zero,65536)==65536&&!fsync(fd));free(zero);
    assert(!pthread_barrier_init(&gate,NULL,16));pthread_t ids[16];
    for(uintptr_t lane=0;lane<16;lane++)assert(!pthread_create(&ids[lane],NULL,write_lane,(void*)lane));
    for(unsigned lane=0;lane<16;lane++)assert(!pthread_join(ids[lane],NULL));
    assert(!pthread_barrier_destroy(&gate)&&!fsync(fd));
    uint64_t *bytes;assert(!posix_memalign((void **)&bytes,4096,4096));
    for(unsigned lane=0;lane<16;lane++) {
        assert(pread(fd,bytes,4096,lane*4096)==4096);
        for(unsigned j=0;j<512;j++)assert(bytes[j]==(((uint64_t)lane<<32)|8191));
    }
    free(bytes);assert(!close(fd)&&!unlink(path));puts("P08_NATIVE_DIO_PASS");return 0;
}
