#import <Foundation/Foundation.h>
#import <unistd.h>
__attribute__((constructor)) static void p01_handshake(void) {
    const char *path = getenv("P01_HANDSHAKE_FILE");
    if (!path || !*path) return;
    int fd = open(path, O_WRONLY|O_CREAT|O_APPEND, 0600);
    if (fd < 0) return;
    dprintf(fd, "HELLO protocol=1.0 component=version-only pid=%d version=1\n", getpid()); close(fd);
}
