# Source from the interactive shell startup file used by SSH and editor terminals.
case $- in *i*) ;; *) return ;; esac
[ -t 0 ] && [ -t 1 ] || return
[ "${_NPU_JOB_NOTICE_SHELL:-}" != "$$" ] || return
_NPU_JOB_NOTICE_SHELL=$$
if [ -r /usr/local/lib/npu-job-scheduler/notice.py ]; then
    /usr/bin/python3 -IsB /usr/local/lib/npu-job-scheduler/notice.py
fi
