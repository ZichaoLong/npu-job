/* Built against the same Slurm tree as slurmd. The empty job-only group is
 * inherited by tasks; no ordinary UID is entered in its membership database. */
#include "config.h"
#include <errno.h>
#include <grp.h>
#include <string.h>
#include "slurm/slurm.h"
#include "src/common/list.h"
#include "src/common/log.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"
#include "src/interfaces/gres.h"
#include "src/slurmd/slurmstepd/slurmstepd_job.h"
#include "site_grant.h"

#ifdef NPU_JOB_HOST_RESOURCES
const char plugin_name[] = "NPU job allocation with host CPU and memory placement";
const char plugin_type[] = "task/npu_job_host";
#else
const char plugin_name[] = "NPU job allocation and developer resource pool";
const char plugin_type[] = "task/npu_job";
#endif
const uint32_t plugin_version = SLURM_VERSION_NUMBER;

int init(void) { return SLURM_SUCCESS; }
int fini(void) { return SLURM_SUCCESS; }
int task_p_slurmd_batch_request(batch_job_launch_msg_t *req) { return SLURM_SUCCESS; }
int task_p_slurmd_launch_request(launch_tasks_request_msg_t *req, uint32_t node, char **msg) { return SLURM_SUCCESS; }

int task_p_pre_setuid(stepd_step_rec_t *step)
{
    struct site_grant grant;
    uint32_t mask = 0;
    if (read_site_grant(step->step_id.job_id, &grant) || grant.uid != step->uid ||
        grant.restart != step->job_restart_cnt)
        return error("npu-job: no applicable site grant for job %u", step->step_id.job_id);
    list_t *devices = gres_g_get_devices(step->job_gres_list, true, 0, NULL, 0, step);
    if (!devices)
        return error("npu-job: job credential has no devices");
    list_itr_t *it = list_iterator_create(devices);
    gres_device_t *dev;
    while ((dev = list_next(it))) {
        int id; char extra;
        if (dev->alloc && dev->path && sscanf(dev->path, "/dev/davinci%d%c", &id, &extra) == 1
                && id >= 0 && id < NPU_JOB_MASK_BITS)
            mask |= UINT32_C(1) << id;
    }
    list_iterator_destroy(it);
    FREE_NULL_LIST(devices);
    if (mask != grant.mask)
        return error("npu-job: allocated device mask %04x differs from site grant %04x", mask, grant.mask);
    struct group *access = getgrnam("npu-job-device");
    if (!access)
        return error("npu-job: job access group unavailable");
    for (int i = 0; i < step->ngids; i++)
        if (step->gids[i] == access->gr_gid)
            return SLURM_SUCCESS;
    xrealloc(step->gids, (step->ngids + 1) * sizeof(*step->gids));
    step->gids[step->ngids] = access->gr_gid;
    if (step->gr_names) {
        xrealloc(step->gr_names, (step->ngids + 2) * sizeof(*step->gr_names));
        step->gr_names[step->ngids] = xstrdup("npu-job-device");
        step->gr_names[step->ngids + 1] = NULL;
    }
    step->ngids++;
    return SLURM_SUCCESS;
}

/* Slurm's task/cgroup must run first. Never move a process out of the
 * delegated scope: all controllers share the same tree on a unified host. */
int task_p_pre_launch_priv(stepd_step_rec_t *step, uint32_t node_tid, uint32_t unused)
{
    char path[128], prefix[160], line[PATH_MAX];
#ifdef NPU_JOB_HOST_RESOURCES
    const char *slice = "system.slice";
#else
    const char *slice = "user.slice";
#endif
    pid_t pid = step->task[node_tid]->pid;
    snprintf(path, sizeof(path), "/proc/%d/cgroup", (int)pid);
    snprintf(prefix, sizeof(prefix), "0::/%s/slurmstepd.scope/job_%u/step_",
             slice, step->step_id.job_id);
    FILE *f = fopen(path, "re");
    if (!f)
        return error("npu-job: cannot read %s: %m", path);
    bool ok = fgets(line, sizeof(line), f) &&
              !strncmp(line, prefix, strlen(prefix)) &&
              strstr(line + strlen(prefix), "/user/task_") &&
              fgetc(f) == EOF && !ferror(f);
    fclose(f);
    if (!ok)
        return error("npu-job: pid %d outside the expected v2 task group", (int)pid);
    return SLURM_SUCCESS;
}
int task_p_pre_launch(stepd_step_rec_t *step) { return SLURM_SUCCESS; }
int task_p_post_term(stepd_step_rec_t *step, stepd_step_task_info_t *task) { return SLURM_SUCCESS; }
int task_p_post_step(stepd_step_rec_t *step) { return SLURM_SUCCESS; }
int task_p_add_pid(pid_t pid) { return SLURM_SUCCESS; }
