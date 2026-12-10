# Load the normal interactive environment before measuring the first prompt.
[[ ! -r ~/.bashrc ]] || source ~/.bashrc
_npu_job_first_prompt() {
    if [[ -z ${_npu_job_prompt_reported-} ]]; then
        _npu_job_prompt_reported=1
        /usr/bin/python3 -EsB /usr/local/lib/npu-job-scheduler/interactive_session.py
    fi
}
if [[ $(declare -p PROMPT_COMMAND 2>/dev/null) == "declare -a "* ]]; then
    PROMPT_COMMAND+=(_npu_job_first_prompt)
else
    PROMPT_COMMAND="${PROMPT_COMMAND:+$PROMPT_COMMAND; }_npu_job_first_prompt"
fi
