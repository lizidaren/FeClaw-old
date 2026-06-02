/**
 * feclaw-netns-helper.c
 * 
 * FeClaw 沙箱网络命名空间辅助工具
 * 
 * 单一职责：以最小的 root 权限窗口进入 feclaw-sandbox 网络命名空间，
 * 然后立即丢弃所有特权，再 exec bwrap。
 * 
 * root 窗口期：~0.012ms (setns → setuid → prctl)
 * 
 * 安全属性：
 * - 静态编译（gcc -static），无 .so 依赖，LD_PRELOAD 无效
 * - setns() 后立即 setuid(getuid()) 丢弃 root
 * - prctl(NO_NEW_PRIVS) 锁死，后续进程无法提权
 * - setgroups(0, NULL) 清除所有 supplementary groups
 * 
 * 编译安装：
 *   sudo gcc -static -O2 -o /usr/local/libexec/feclaw/helper deploy/helper/helper.c
 *   sudo chown root:root /usr/local/libexec/feclaw/helper
 *   sudo chmod u+s /usr/local/libexec/feclaw/helper
 *   # 验证：ls -la /usr/local/libexec/feclaw/helper
 *   # 输出：-rwsr-xr-x 1 root root ... helper
 */

#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <sched.h>
#include <sys/prctl.h>
#include <sys/types.h>
#include <fcntl.h>
#include <grp.h>

#define NETNS_PATH "/var/run/netns/feclaw-sandbox"

int main(int argc, char *argv[]) {
    if (argc < 2) {
        fprintf(stderr, "Usage: %s <command> [args...]\n", argv[0]);
        return 1;
    }

    // 1. Open the shared network namespace fd
    int netns_fd = open(NETNS_PATH, O_RDONLY);
    if (netns_fd < 0) {
        perror("open netns");
        return 1;
    }

    // 2. Enter the shared network namespace
    //    This requires CAP_SYS_ADMIN (avail via setuid root)
    if (setns(netns_fd, CLONE_NEWNET) != 0) {
        perror("setns");
        close(netns_fd);
        return 1;
    }
    close(netns_fd);

    // 3. ⭐ DROP ALL PRIVILEGES ⭐
    //    Order: lock FIRST (prevents any possibility of re-gaining privs),
    //    then drop supplementary groups, primary group, and user.

    // Lock: No new privileges — even if setuid/setgid fail later, process
    // cannot regain privileges via execve of setuid binaries
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        perror("prctl NO_NEW_PRIVS");
        return 1;
    }

    // Clear supplementary groups (docker, adm, sudo, etc.)
    if (setgroups(0, NULL) != 0) {
        perror("setgroups");
        return 1;
    }

    // Drop group: EGID = RGID
    if (setgid(getgid()) != 0) {
        perror("setgid");
        return 1;
    }

    // Drop user: EUID = RUID (lch) — after this point, ALL privileges are lost
    if (setuid(getuid()) != 0) {
        perror("setuid");
        return 1;
    }

    // 5. Exec the target command (e.g., bwrap)
    //    execvp searches PATH, preserving the argument structure
    //    Note: we pass argv[1] onwards, NOT including argv[0]
    execvp(argv[1], &argv[1]);

    // execvp only returns on error
    perror("execvp");
    return 1;
}
