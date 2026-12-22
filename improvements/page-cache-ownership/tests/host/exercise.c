// SPDX-License-Identifier: GPL-2.0
/* Runs as the only experiment in a disposable L1. No VMM threads or devices. */
#include <errno.h>
#include <fcntl.h>
#include <linux/kvm.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>
#include "protocol.h"

#define PAGE 4096
#define EXPECT(expr) do { if (!(expr)) { \
	fprintf(stderr, "trial line %d failed: %s (errno %d)\n", __LINE__, #expr, errno); \
	exit(1); } } while (0)

static void *ram(void *at)
{
	void *p = mmap(at, PAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS |
		       (at ? MAP_FIXED_NOREPLACE : 0), -1, 0);

	EXPECT(p != MAP_FAILED && (!at || p == at));
	EXPECT(!madvise(p, PAGE, MADV_NOHUGEPAGE));
	return p;
}

static void slot(int vm, unsigned int id, void *data, int readonly)
{
	struct kvm_userspace_memory_region region = {
		.slot = id, .guest_phys_addr = id * PAGE, .memory_size = data ? PAGE : 0,
		.userspace_addr = (uintptr_t)data, .flags = readonly ? KVM_MEM_READONLY : 0,
	};

	EXPECT(!ioctl(vm, KVM_SET_USER_MEMORY_REGION, &region));
}

static void step(int cpu, struct kvm_run *run, unsigned long rip, int expected)
{
	struct kvm_regs regs = { .rip = rip, .rflags = 2 };

	EXPECT(!ioctl(cpu, KVM_SET_REGS, &regs));
	EXPECT(!ioctl(cpu, KVM_RUN, 0) && run->exit_reason == KVM_EXIT_HLT);
	EXPECT(!ioctl(cpu, KVM_GET_REGS, &regs) && (unsigned char)regs.rax == expected);
}

/* A one-byte real-mode read from slot 1. Only the writer runs the second
 * fragment, which writes and reads a sentinel through the replacement slot.
 */
static void machine(int writer, unsigned char *data)
{
	static const unsigned char code[] = {
		0xa0, 0x00, 0x10, 0xf4,                         /* mov al,[4096]; hlt */
		0xc6, 0x06, 0x00, 0x10, REUSED, 0xa0, 0x00, 0x10, 0xf4,
	};
	int kvm = open("/dev/kvm", O_RDWR | O_CLOEXEC);
	struct kvm_sregs seg;
	void *text = ram(NULL);

	EXPECT(kvm >= 0 && ioctl(kvm, KVM_GET_API_VERSION, 0) == KVM_API_VERSION);
	EXPECT(ioctl(kvm, KVM_CHECK_EXTENSION, KVM_CAP_READONLY_MEM) > 0);
	int vm = ioctl(kvm, KVM_CREATE_VM, 0);
	EXPECT(vm >= 0 && !ioctl(vm, KVM_SET_TSS_ADDR, 0xfffbd000UL));
	memcpy(text, code, sizeof(code));
	slot(vm, 0, text, 0);
	slot(vm, 1, data, writer < 0);
	int cpu = ioctl(vm, KVM_CREATE_VCPU, 0);
	int len = ioctl(kvm, KVM_GET_VCPU_MMAP_SIZE, 0);
	EXPECT(cpu >= 0 && len >= (int)sizeof(struct kvm_run));
	struct kvm_run *run = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED, cpu, 0);
	EXPECT(run != MAP_FAILED && !ioctl(cpu, KVM_GET_SREGS, &seg));
	seg.cs.base = seg.cs.selector = 0;
	EXPECT(!ioctl(cpu, KVM_SET_SREGS, &seg));
	step(cpu, run, 0, writer < 0 ? CONTROL : ORIGINAL);
	if (writer >= 0) {
		EXPECT(!ioctl(writer, HOLD_ANON, (unsigned long)data));
		EXPECT(ioctl(writer, GET_VIEW, TRIAL_VERSION) == -1 && errno == EBUSY);
		slot(vm, 1, NULL, 0);
		EXPECT(!munmap(data, PAGE));
		EXPECT(ioctl(writer, CHECK_HELD, 0) == 1024);
		data = ram(data);
		EXPECT(*data == 0);
		slot(vm, 1, data, 0);
		step(cpu, run, 4, REUSED);
		EXPECT(*data == REUSED && ioctl(writer, CHECK_HELD, 0) == 1024);
	}
	EXPECT(!munmap(run, len) && !close(cpu) && !close(vm) && !close(kvm));
	EXPECT(!munmap(text, PAGE) && !munmap(data, PAGE));
}

static void finish(pid_t pid)
{
	int status;
	EXPECT(pid > 0 && waitpid(pid, &status, 0) == pid && WIFEXITED(status) && !WEXITSTATUS(status));
}

static void bounds(int fd)
{
	EXPECT(mmap(NULL, PAGE, PROT_READ, MAP_SHARED, fd, PAGE) == MAP_FAILED && errno == ERANGE);
	EXPECT(mmap(NULL, PAGE * 2, PROT_READ, MAP_SHARED, fd, 0) == MAP_FAILED && errno == ERANGE);
	EXPECT(mmap(NULL, PAGE, PROT_WRITE, MAP_SHARED, fd, 0) == MAP_FAILED && errno == EACCES);
	EXPECT(write(fd, "x", 1) == -1 && errno == EBADF);
}

static void retire(int owner, int view, int refs)
{
	EXPECT(!ioctl(owner, RETIRE_VIEW, 0));
	EXPECT(ioctl(owner, GET_VIEW, TRIAL_VERSION) == -1 && errno == ESTALE);
	EXPECT(mmap(NULL, PAGE, PROT_READ, MAP_SHARED, view, 0) == MAP_FAILED && errno == ESTALE);
	EXPECT(ioctl(owner, DROP_HELD, 0) == -1 && errno == EBUSY);
	EXPECT(!close(view));
	EXPECT(ioctl(owner, CHECK_HELD, 0) == refs);
	EXPECT(!ioctl(owner, DROP_HELD, 0));
	EXPECT(ioctl(owner, CHECK_HELD, 0) == -1 && errno == EBUSY);
	EXPECT(!close(owner));
}

int main(void)
{
	EXPECT(sysconf(_SC_PAGESIZE) == PAGE);
	/* Positive control through exactly the same view ops, on a different page. */
	int control = open("/dev/idax_trial", O_RDWR | O_CLOEXEC);
	EXPECT(control >= 0 && !ioctl(control, MAKE_CONTROL, 0));
	int view = ioctl(control, GET_VIEW, TRIAL_VERSION);
	EXPECT(view >= 0);
	bounds(view);
	unsigned char *p = mmap(NULL, PAGE, PROT_READ, MAP_SHARED, view, 0);
	EXPECT(p != MAP_FAILED && *p == CONTROL);
	EXPECT(mprotect(p, PAGE, PROT_READ | PROT_WRITE) == -1 && errno == EACCES);
	machine(-1, p);
	retire(control, view, 1);
	puts("IDAX_CONTROL readonly_kvm=1 upgrade_denied=1 released=1");
	fflush(stdout);

	int owner = open("/dev/idax_trial", O_RDWR | O_CLOEXEC);
	EXPECT(owner >= 0);
	pid_t pid = fork();
	if (!pid) {
		unsigned char *page = ram(NULL);
		memset(page, ORIGINAL, PAGE);
		machine(owner, page);
		_exit(0);
	}
	finish(pid);
	EXPECT(ioctl(owner, CHECK_HELD, 0) == 1024);
	EXPECT(ioctl(owner, GET_VIEW, TRIAL_VERSION + 1) == -1 && errno == ESTALE);
	view = ioctl(owner, GET_VIEW, TRIAL_VERSION);
	EXPECT(view >= 0);
	for (int i = 0; i < 2; i++) {
		pid = fork();
		if (!pid) {
			EXPECT(!close(owner));
			bounds(view);
			EXPECT(mmap(NULL, PAGE, PROT_READ, MAP_SHARED, view, 0) == MAP_FAILED &&
			       errno == EINVAL);
			_exit(0);
		}
		finish(pid);
	}
	/* Count the actual vm_insert_page return, never an earlier mmap failure. */
	EXPECT(ioctl(owner, REJECTIONS, 0) == 2);
	retire(owner, view, 1024);
	puts("IDAX_TEST_OK control_kvm=1 same_at_pin=1 unbound_maps=0 pin_refs=1024 "
	     "gpa_reused=1 writer_exited=1 original_intact=1 insert_einval=2 "
	     "anon_readers=0 anon_kvm=0 pins_left=0");
	return 0;
}
