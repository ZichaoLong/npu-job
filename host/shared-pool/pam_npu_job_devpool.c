/* Session placement only. The site PAM fragment selects members of devusers. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <syslog.h>
#include <unistd.h>
#include <security/pam_modules.h>
#include <security/pam_ext.h>

#define MEMORY_POOL "/user.slice"
#define CPU_POOL "/npu-job-dev"
#define CGROOT "/sys/fs/cgroup"

static bool in_pool(const char *path, const char *group) {
    size_t n = strlen(group);
    return strncmp(path, group, n) == 0 &&
           (path[n] == '\0' || path[n] == '/');
}

static int attach_self(const char *file) {
    int fd = open(file, O_WRONLY | O_CLOEXEC);
    if (fd < 0)
        return -1;
    /* Writing zero moves the calling process, including its threads. */
    ssize_t n = write(fd, "0", 1);
    int err = errno;
    close(fd);
    if (n != 1) {
        errno = n < 0 ? err : EIO;
        return -1;
    }
    return 0;
}

PAM_EXTERN int pam_sm_open_session(pam_handle_t *pamh, int flags,
                                   int argc, const char **argv) {
    (void)flags; (void)argc; (void)argv;
    FILE *f = fopen("/proc/self/cgroup", "re");
    if (f == NULL) {
        pam_syslog(pamh, LOG_ERR, "read /proc/self/cgroup: %m");
        return PAM_SESSION_ERR;
    }
    char line[4096];
    bool memory_seen = false, cpu_seen = false;
    bool memory_inside = false, cpu_inside = false;
    while (fgets(line, sizeof(line), f) != NULL) {
        char *controller = strchr(line, ':');
        if (controller == NULL) continue;
        char *path = strchr(++controller, ':');
        if (path == NULL) continue;
        *path++ = '\0';
        path[strcspn(path, "\n")] = '\0';
        if (strcmp(controller, "memory") == 0) {
            memory_seen = true;
            memory_inside = in_pool(path, MEMORY_POOL);
        } else if (strcmp(controller, "cpuset") == 0) {
            cpu_seen = true;
            cpu_inside = in_pool(path, CPU_POOL);
        }
    }
    fclose(f);
    if (!memory_seen || !cpu_seen) {
        pam_syslog(pamh, LOG_ERR, "expected v1 memory and cpuset controllers");
        return PAM_SESSION_ERR;
    }
    if (!memory_inside &&
        attach_self(CGROOT "/memory" MEMORY_POOL "/cgroup.procs") != 0) {
        pam_syslog(pamh, LOG_ERR, "attach to development memory pool: %m");
        return PAM_SESSION_ERR;
    }
    if (!cpu_inside) {
        cpu_set_t old;
        if (sched_getaffinity(0, sizeof(old), &old) < 0 ||
            attach_self(CGROOT "/cpuset" CPU_POOL "/cgroup.procs") < 0) {
            pam_syslog(pamh, LOG_ERR, "attach to development CPU pool: %m");
            return PAM_SESSION_ERR;
        }
        /* The kernel intersects this earlier affinity with the new cpuset. */
        if (sched_setaffinity(0, sizeof(old), &old) < 0 && errno != EINVAL) {
            pam_syslog(pamh, LOG_ERR, "restore compatible thread affinity: %m");
            return PAM_SESSION_ERR;
        }
    }
    return PAM_SUCCESS;
}

PAM_EXTERN int pam_sm_close_session(pam_handle_t *pamh, int flags,
                                    int argc, const char **argv) {
    (void)pamh; (void)flags; (void)argc; (void)argv;
    return PAM_SUCCESS;
}
