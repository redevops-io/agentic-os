/* Stand-in for the Store launcher in the sandboxed full-UI check (packaging/macos/sandbox_ui_check.py); never shipped.
 * The launcher's Start is a button, so the check replaces the main executable of a COPY of the Store app with this program and
 * signs the copy with the app's own entitlements under a scratch bundle id. It spawns Contents/MacOS/redevops-sidecar beside itself
 * with its own arguments, environment and stdio (so the stdin tether reaches the sidecar, as with the launcher), waits for it and
 * returns its status. The sidecar inherits the sandbox of this process. */
#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
extern char **environ;
int main(int argc, char **argv) {
    char exe[PATH_MAX], real[PATH_MAX], child[PATH_MAX];
    uint32_t sz = sizeof exe;
    (void)argc;
    if (_NSGetExecutablePath(exe, &sz) != 0 || realpath(exe, real) == NULL) return 70;
    snprintf(child, sizeof child, "%s/redevops-sidecar", dirname(real));
    argv[0] = child;
    pid_t pid;
    int rc = posix_spawn(&pid, child, NULL, NULL, argv, environ);
    if (rc != 0) { fprintf(stderr, "sandbox-check-host: posix_spawn: %s\n", strerror(rc)); return 72; }
    fprintf(stderr, "sandbox-check-host: pid %d spawned sidecar pid %d\n", getpid(), pid);
    int st;
    while (waitpid(pid, &st, 0) < 0) { if (errno != EINTR) return 73; }
    if (WIFEXITED(st)) return WEXITSTATUS(st);
    return 128 + WTERMSIG(st);
}
