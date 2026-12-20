/* Verify a developer's existing scope or allocate one for non-logind PAM
 * callers such as runuser. Never migrate processes between user subtrees. */
#include <stdio.h>
#include <pwd.h>
#include <string.h>
#include <syslog.h>
#include <sys/types.h>
#include <unistd.h>
#include <security/pam_modules.h>
#include <security/pam_ext.h>
#include <systemd/sd-bus.h>

static int read_line(const char *file, char *line, size_t size) {
    FILE *f = fopen(file, "re");
    if (!f) return -1;
    int ok = fgets(line, size, f) && strchr(line, '\n') && fgetc(f) == EOF && !ferror(f);
    fclose(f);
    if (!ok) return -1;
    line[strcspn(line, "\n")] = 0;
    return 0;
}

static int in_pool(void) {
    char current[4096];
    if (read_line("/proc/self/cgroup", current, sizeof(current)) ||
        strncmp(current, "0::/", 4)) return -1;
    return !strncmp(current, "0::/user.slice/", strlen("0::/user.slice/"));
}

static int scope(pam_handle_t *pamh) {
    const char *name = NULL;
    if (pam_get_user(pamh, &name, NULL) != PAM_SUCCESS || !name) return -1;
    struct passwd pw, *result_pw = NULL;
    char buf[16384], slice[80];
    if (getpwnam_r(name, &pw, buf, sizeof(buf), &result_pw) || !result_pw || !pw.pw_uid)
        return -1;
    snprintf(slice, sizeof(slice), "user-%u.slice", (unsigned)pw.pw_uid);
    sd_bus *bus = NULL;
    sd_bus_error error = SD_BUS_ERROR_NULL;
    char unit[80];
    snprintf(unit, sizeof(unit), "devsession-%u.scope", (unsigned)getpid());
    /* Never use an address supplied by the session being opened. */
    int result = sd_bus_new(&bus);
    if (result >= 0) result = sd_bus_set_address(bus, "unix:path=/run/dbus/system_bus_socket");
    if (result >= 0) result = sd_bus_set_bus_client(bus, 1);
    if (result >= 0) result = sd_bus_start(bus);
    if (result >= 0)
        result = sd_bus_call_method(bus, "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
            "StartTransientUnit", &error, NULL, "ssa(sv)a(sa(sv))", unit, "fail",
            2, "Slice", "s", slice, "PIDs", "au", 1, (unsigned)getpid(), 0);
    sd_bus_error_free(&error);
    sd_bus_unref(bus);
    if (result < 0) return -1;
    for (int retry = 0; retry < 100; ++retry) {
        if (in_pool() == 1) return 0;
        usleep(10000);
    }
    return -1;
}

PAM_EXTERN int pam_sm_open_session(pam_handle_t *pamh, int flags, int argc, const char **argv) {
    char expected[4096], cpu[4096], memory[80];
    if (read_line("/run/npu-job-devpool/ready", expected, sizeof(expected)) ||
        read_line("/sys/fs/cgroup/user.slice/cpuset.cpus.effective", cpu, sizeof(cpu)) ||
        read_line("/sys/fs/cgroup/user.slice/memory.max", memory, sizeof(memory)))
        goto reject;
    char *limit = strchr(expected, ' ');
    if (!limit) goto reject;
    *limit++ = 0;
    if (strcmp(cpu, expected) || strcmp(limit, memory)) goto reject;
    int state = in_pool();
    if (state < 0 || (!state && scope(pamh))) goto reject;
    return PAM_SUCCESS;
reject:
    pam_syslog(pamh, LOG_ERR, "development cgroup unavailable or unverified");
    return PAM_SESSION_ERR;
}

PAM_EXTERN int pam_sm_close_session(pam_handle_t *pamh, int flags, int argc, const char **argv) {
    return PAM_SUCCESS;
}
