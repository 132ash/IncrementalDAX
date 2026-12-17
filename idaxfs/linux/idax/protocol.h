/* SPDX-License-Identifier: GPL-2.0-only */
/* Fixed little-endian PCI register ABI, shared by the VMM and guest driver. */
#ifndef IDAX_PROTOCOL_H
#define IDAX_PROTOCOL_H
#define IDAX_VENDOR 0x1b36
#define IDAX_DEVICE 0x0015
#define IDAX_VERSION 2
#define IDAX_CAPACITY (4ULL << 30)
#define IDAX_MAX_BINDINGS 1024
#define IDAX_CTRL_SIZE (128 << 10)
#define IDAX_REG_VERSION 0
#define IDAX_REG_CAPACITY 8
#define IDAX_REG_SELECT 16
#define IDAX_REG_GENERATION 24
#define IDAX_REG_HOLD 32
#define IDAX_REG_RESULT 40
#define IDAX_REG_PREPARE 48
#define IDAX_REG_COMPLETE 56 /* completion slot mask; write-one-to-clear IRQ */
#define IDAX_REG_WINDOW 64 /* synchronous DMA: op, binding, generation, source, length, alias, token, errno */
/* Synchronous DMA: count, errno, acknowledged pages, host ns, four
 * bitmap words, then at most 252 pairs (guest physical address, length). */
#define IDAX_REG_DISCARD 72
#define IDAX_WINDOW_BYTES (1ULL << 30)
#define IDAX_WINDOW_MAP 1
#define IDAX_WINDOW_UNMAP 2
#define IDAX_WINDOW_PREPARE 3 /* bounded source advice before a short read */
/* DMA request: binding, generation, offset, length, completed, errno,
 * sequence<<1 | prediction, completed sequence. Two owned 64-byte slots; one demand and one forecast.
 * QEMU bounds all asynchronous source work to 16 MiB per device. */
#define IDAX_MAP_WORDS 8
#define IDAX_MAP_BYTES 64
#define IDAX_MAP_BUDGET (16ULL << 20)
#define IDAX_TABLE 4096
#define IDAX_RECORD_SIZE 64
#define IDAX_READY 0
#define IDAX_OFFSET 8
#define IDAX_LENGTH 16
#define IDAX_GENERATION 24
#define IDAX_LAYER 32
#define IDAX_REFS 40
#define IDAX_FILE_OFFSET 48
#define IDAX_FLAGS 56
#define IDAX_BINDING_POOL 1
#define IDAX_BINDING_WRITABLE 2
#define IDAX_ACQUIRE 1
#define IDAX_RELEASE 2
#endif

/* Input word 5: promote confirmed stream VMA policy without waiting for I/O. */
#define IDAX_MAP_HINT 1ULL
/* Word 4 packs the immutable extent's begin/end page offsets, 32 bits each. */
#define IDAX_MAP_HINT_BOUNDED 2ULL
/* These hints complete during the MMIO write and need no completion IRQ. */
#define IDAX_MAP_HINT_SYNC 3ULL
#define IDAX_MAP_HINT_BOUNDED_SYNC 4ULL

/* Completed hint word 4: VMA policy was promoted; no body residency claim. */
#define IDAX_MAP_POLICY_HUGE (1ULL << 63)
#define IDAX_MAP_POLICY_INTERIOR (1ULL << 62)
