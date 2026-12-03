/* Bounded validation and relocation of the existing little-endian catalog. */
#include <stdint.h>
#include <string.h>
#include <limits.h>

#define PAGE 4096ULL
#define MAX_DATA (2ULL << 20)
#define MAX_RECORDS 8192
#define MAX_WINDOWS 1024

static uint64_t word(const unsigned char *p)
{
    uint64_t v;
    memcpy(&v, p, sizeof(v));
    return v;
}

static int extent_valid(const unsigned char *p, uint64_t size, uint64_t end,
                        uint64_t begin, uint64_t span, int tail)
{
    uint64_t logical = word(p), offset = word(p + 8), length = word(p + 16);
    uint64_t coverage = tail ? (size + PAGE - 1) & ~(PAGE - 1) : size;
    return length && !((logical | offset | length) % PAGE) &&
        end <= logical && logical <= size && length <= coverage - logical &&
        offset >= begin && offset - begin <= span && length <= span - (offset - begin);
}

int idax_catalog_validate(const unsigned char *data, uint64_t bytes,
        uint64_t base, uint64_t index, uint64_t count,
        const uint64_t *windows, uint64_t nw, const uint64_t *batches, uint64_t nb)
{
    uint64_t end, previous = 0, batch_start, batch_count = 0, batch = 0;
    uint32_t tail = 0;
    if (base > bytes || bytes - base < 24 || index < base + 24 || index > bytes ||
        count > (bytes - index) / 16 || index + count * 16 != bytes || nw > MAX_WINDOWS)
        return -1;
    if (bytes >= 32 && !memcmp(data,"IDAXPRE1",8)) memcpy(&tail,data+12,4);
    if (tail > 1) return -1;
    end = batch_start = base + 24;
    for (uint64_t n = 0; n < count; n++) {
        uint64_t ino = word(data + index + n * 16), offset = word(data + index + n * 16 + 8);
        uint64_t size, extents, file_end = 0;
        if (!ino || ino <= previous || ino > UINT32_MAX || offset > index - base ||
            offset + base != end || index - end < 32) return -2;
        offset += base;
        size = word(data + offset + 16); extents = word(data + offset + 24);
        if (word(data + offset) != ino || word(data + offset + 8) > UINT32_MAX ||
            size > INT64_MAX || extents > (index - offset - 32) / 40) return -3;
        end = offset + 32 + extents * 40;
        if (end - offset > MAX_DATA) return -4;
        for (uint64_t at = offset + 32; at < end; at += 40) {
            uint64_t slot = word(data + at + 24);
            if (slot >= nw || word(data + at + 32) != 1 ||
                !extent_valid(data + at, size, file_end, windows[slot * 3 + 1], windows[slot * 3 + 2], tail))
                return -5;
            file_end = word(data + at) + word(data + at + 16);
        }
        if (batch_count && (batch_count == MAX_RECORDS || end - batch_start > MAX_DATA)) {
            if (batch >= nb || batches[batch * 3] != batch_start - base ||
                batches[batch * 3 + 1] != offset - batch_start || batches[batch * 3 + 2] != batch_count)
                return -6;
            batch++; batch_start = offset; batch_count = 0;
        }
        batch_count++; previous = ino;
    }
    if (end != index) return -7;
    if (batch_count) {
        if (batch >= nb || batches[batch * 3] != batch_start - base ||
            batches[batch * 3 + 1] != end - batch_start || batches[batch * 3 + 2] != batch_count)
            return -6;
        batch++;
    }
    return batch == nb ? 0 : -6;
}

struct record { uint64_t ino, generation, size, extents, count; };

/* Resolve immutable identities without constructing extent objects. A caller
 * applies its generation delta afterwards; missing/stale entries use UINT64_MAX. */
int idax_catalog_identities(const unsigned char *data, uint64_t bytes,
        uint64_t base, uint64_t index, uint64_t count,
        const uint64_t *keys, uint64_t nkeys, uint64_t *sizes)
{
    if (base > index || index > bytes || count > (bytes - index) / 16 || nkeys > MAX_RECORDS)
        return -1;
    for (uint64_t n = 0; n < nkeys; n++) {
        uint64_t ino = keys[n * 2], generation = keys[n * 2 + 1], lo = 0, hi = count;
        if (ino > UINT32_MAX || generation > UINT32_MAX) return -2;
        sizes[n] = UINT64_MAX;
        while (lo < hi) {
            uint64_t mid = lo + (hi - lo) / 2;
            if (word(data + index + mid * 16) < ino) lo = mid + 1;
            else hi = mid;
        }
        if (lo < count && word(data + index + lo * 16) == ino) {
            uint64_t offset = word(data + index + lo * 16 + 8);
            if (offset > index - base || index - base - offset < 32) return -3;
            offset += base;
            if (word(data + offset) != ino || word(data + offset + 16) > INT64_MAX) return -4;
            if (word(data + offset + 8) == generation) sizes[n] = word(data + offset + 16);
        }
    }
    return 0;
}

int64_t idax_catalog_decode(unsigned char *data, uint64_t bytes,
        struct record *records, uint64_t capacity)
{
    uint32_t header[4];
    uint64_t count, nw, at, previous = 0, total = 0;
    if (bytes < 24 || bytes > 24 + MAX_WINDOWS * 40 + MAX_DATA || memcmp(data, "IDAXRPC1", 8)) return -1;
    memcpy(header, data + 8, sizeof(header));
    count = header[1]; nw = header[2];
    if ((header[0] != 1 && header[0] != 2) || !count || count > MAX_RECORDS || count > capacity ||
        nw > MAX_WINDOWS || header[3] > MAX_DATA || 24 + nw * 40 + header[3] != bytes) return -2;
    for (uint64_t n = 0; n < nw; n++) {
        const unsigned char *w = data + 24 + n * 40;
        uint64_t aperture = word(w + 16), begin = word(w + 24), span = word(w + 32);
        if (word(w) >= MAX_WINDOWS || !word(w + 8) || !span ||
            (aperture | begin | span) % PAGE || aperture > UINT64_MAX - span || begin > UINT64_MAX - span)
            return -3;
    }
    at = 24 + nw * 40;
    for (uint64_t n = 0; n < count; n++) {
        uint64_t ino, generation, size, extents, file_end = 0;
        if (bytes - at < 32) return -4;
        ino = word(data + at); generation = word(data + at + 8);
        size = word(data + at + 16); extents = word(data + at + 24); at += 32;
        if (ino <= previous || ino > UINT32_MAX || generation > UINT32_MAX || size > INT64_MAX ||
            extents > (bytes - at) / 40) return -5;
        records[n] = (struct record){ino, generation, size, (uintptr_t)(data + at), extents};
        for (uint64_t e = 0; e < extents; e++, at += 40) {
            uint64_t slot = word(data + at + 24), translated[5];
            const unsigned char *w;
            if (slot >= nw || word(data + at + 32) != 1) return -6;
            w = data + 24 + slot * 40;
            if (!extent_valid(data + at, size, file_end, word(w + 24), word(w + 32), header[0] == 2)) return -7;
            translated[0] = word(data + at);
            translated[1] = word(w + 16) + (word(data + at + 8) - word(w + 24));
            translated[2] = word(data + at + 16); translated[3] = word(w); translated[4] = word(w + 8);
            memcpy(data + at, translated, sizeof(translated));
            file_end = translated[0] + translated[2];
        }
        previous = ino; total += extents;
    }
    return at == bytes ? (int64_t)total : -8;
}
