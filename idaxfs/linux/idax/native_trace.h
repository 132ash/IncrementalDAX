/* SPDX-License-Identifier: GPL-2.0-only */
#undef TRACE_SYSTEM
#define TRACE_SYSTEM idax_native
#if !defined(_IDAX_NATIVE_TRACE_H) || defined(TRACE_HEADER_MULTI_READ)
#define _IDAX_NATIVE_TRACE_H
#include <linux/tracepoint.h>

/* Page-aligned source coordinates: read copy, mmap fault, PTE publication,
 * and descriptor-free short source reads (kind 3). */
TRACE_EVENT(idax_native_access,
    TP_PROTO(unsigned int kind, u64 binding, u64 generation, u64 offset, u64 length),
    TP_ARGS(kind, binding, generation, offset, length),
    TP_STRUCT__entry(
        __field(unsigned int, kind)
        __field(u64, binding)
        __field(u64, generation)
        __field(u64, offset)
        __field(u64, length)
    ),
    TP_fast_assign(
        __entry->kind = kind;
        __entry->binding = binding;
        __entry->generation = generation;
        __entry->offset = offset;
        __entry->length = length;
    ),
    TP_printk("kind=%u binding=%llu generation=%llu offset=%llu length=%llu",
        __entry->kind, __entry->binding, __entry->generation,
        __entry->offset, __entry->length)
);
#endif
#undef TRACE_INCLUDE_PATH
#define TRACE_INCLUDE_PATH .
#undef TRACE_INCLUDE_FILE
#define TRACE_INCLUDE_FILE native_trace
#include <trace/define_trace.h>
