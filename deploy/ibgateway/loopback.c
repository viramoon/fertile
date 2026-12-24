// Bind the selected Gateway API or supervised Theta listener to IPv4 loopback.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>

int bind(int fd, const struct sockaddr *addr, socklen_t length) {
    int (*system_bind)(int, const struct sockaddr *, socklen_t) = dlsym(RTLD_NEXT, "bind");
    if (!system_bind) { errno = ENOSYS; return -1; }
    if (addr && addr->sa_family == AF_INET && length >= sizeof(struct sockaddr_in)) {
        struct sockaddr_in local = *(const struct sockaddr_in *)addr;
        unsigned port = ntohs(local.sin_port);
        if ((port == 25503 || port == 25520) && getenv("FERTILE_THETA_LOCAL")) {
            local.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
            return system_bind(fd, (struct sockaddr *)&local, sizeof(local));
        }
        if (port == 4001 || port == 4002) {
            const char *setting = getenv("FERTILE_IB_API_PORT");
            const char *required = port == 4001 ? "4001" : "4002";
            if (strcmp(setting ? setting : "4002", required) != 0) { errno = EACCES; return -1; }
            local.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
            return system_bind(fd, (struct sockaddr *)&local, sizeof(local));
        }
    } else if (addr && addr->sa_family == AF_INET6 && length >= sizeof(struct sockaddr_in6)) {
        unsigned port = ntohs(((const struct sockaddr_in6 *)addr)->sin6_port);
        if (((port == 25503 || port == 25520) && getenv("FERTILE_THETA_LOCAL")) || port == 4001 || port == 4002) { errno = EACCES; return -1; }
    }
    return system_bind(fd, addr, length);
}
