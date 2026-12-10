#include <errno.h>
#include <glob.h>
#include <fcntl.h>
#include <stdio.h>
#include <unistd.h>
int main(void) {
    glob_t device_paths = {0};
    if (glob("/dev/davinci[0-9]*", 0, NULL, &device_paths) != 0) return 2;
    int allowed=0;
    for (size_t i = 0; i < device_paths.gl_pathc; ++i) {
        const char *path = device_paths.gl_pathv[i];
        int fd=open(path,O_RDWR|O_CLOEXEC);
        if (fd>=0) { close(fd); allowed++; }
        printf("device=%s access=%s errno=%d\n",path,fd>=0?"allow":"deny",fd>=0?0:errno);
    }
    globfree(&device_paths);
    return allowed?1:0;
}
