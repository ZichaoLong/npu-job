#ifndef NPU_JOB_SITE_GRANT_H
#define NPU_JOB_SITE_GRANT_H
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>

#define NPU_JOB_MASK_BITS (sizeof(uint32_t) * CHAR_BIT)
#include <stdio.h>
#include <sys/stat.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

/* Immutable to users and to both Slurm daemons. Published by atomic rename. */
struct site_grant {
    unsigned uid, restart;
    uint32_t mask;
    long expires;
};

static int read_site_grant(unsigned job, struct site_grant *g)
{
    char name[96];
    struct stat st;
    snprintf(name, sizeof(name), "/var/lib/npu-job-scheduler/grants/%u", job);
    int fd = open(name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0)
        return -1;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_uid || (st.st_mode & 022)) {
        close(fd);
        return -1;
    }
    FILE *f = fdopen(fd, "r");
    if (!f) {
        close(fd);
        return -1;
    }
    uint64_t parsed_mask;
    int fields = fscanf(f, "%u %u %" SCNx64 " %ld", &g->uid, &g->restart, &parsed_mask, &g->expires);
    fclose(f);
    if (fields != 4 || !parsed_mask || parsed_mask > UINT32_MAX)
        return -1;
    g->mask = (uint32_t)parsed_mask;
    return 0;
}
/* Site dispatch writes a typed request for every bit of the grant. */
static inline int matches_site_devices(const char *request, uint32_t mask)
{
    uint32_t seen = 0;
    while (request && *request) {
        if (!strncmp(request, "gres/", 5) || !strncmp(request, "gres:", 5))
            request += 5;
        int n, used = 0;
        if (sscanf(request, "npu:id%2d:1%n", &n, &used) != 1 || !used ||
            n < 0 || (unsigned)n >= NPU_JOB_MASK_BITS || (seen & (UINT32_C(1) << n)))
            return 0;
        seen |= UINT32_C(1) << n;
        request += used;
        if (*request && *request++ != ',')
            return 0;
    }
    return seen == mask;
}
#endif
