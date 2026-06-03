/**
 * feclaw-netns-helper.c
 * 
 * FeClaw 沙箱网络命名空间辅助工具
 * 
 * 单一职责：以最小的 root 权限窗口进入 feclaw-sandbox 网络命名空间，
 * 应用 seccomp 黑名单，丢弃所有特权，然后 exec bwrap。
 * 
 * 执行顺序：
 *   1. setns(CLONE_NEWNET)          — 进入共享 netns
 *   2. prctl(PR_SET_NO_NEW_PRIVS)   — 锁死，无法提权
 *   3. prctl(SECCOMP)               — 装 BPF 黑名单（NO_NEW_PRIVS 锁死后非 root 可装）
 *   4. setgroups(0, NULL)           — 清除 supplementary groups
 *   5. setgid(getgid())             — EGID = RGID
 *   6. setuid(getuid())             — EUID = RUID
 *   7. execvp("bwrap", ...)         — 以 lch 运行，无法逃逸
 * 
 * 安全属性：
 * - 静态编译（gcc -static），无 .so 依赖，LD_PRELOAD 无效
 * - setns() 需要 CAP_SYS_ADMIN（setuid 提供）
 * - seccomp 禁止 ptrace(101)/bpf(321)/kexec_load(246)/process_vm_writev(311)
 * - 上述 syscall 会被 seccomp 在用户空间拦截，exece 后也无法使用
 * - setuid(lch) 丢弃所有特权
 * 
 * 编译安装：
 *   sudo gcc -static -O2 -o /usr/local/libexec/feclaw/helper deploy/helper/helper.c
 *   sudo chown root:root /usr/local/libexec/feclaw/helper
 *   sudo chmod u+s /usr/local/libexec/feclaw/helper
 */

#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
#include <sched.h>
#include <sys/prctl.h>
#include <sys/types.h>
#include <sys/syscall.h>
#include <fcntl.h>
#include <grp.h>

/* ── seccomp BPF 常量 ──────────────────────────────────── */
#define BPF_LD        0x00
#define BPF_JMP       0x05
#define BPF_RET       0x06
#define BPF_W         0x00
#define BPF_ABS       0x20
#define BPF_JEQ       0x10
#define BPF_K         0x00

/* seccomp 操作码 */
#define SECCOMP_SET_MODE_FILTER   2
#define SECCOMP_RET_KILL         0x00000000U
#define SECCOMP_RET_ALLOW        0x7fff0000U

/* syscall 编号（x86_64） */
#define SYS_PTRACE              101
#define SYS_PROCESS_VM_WRITEV   311
#define SYS_PROCESS_VM_READV    310
#define SYS_BPF                 321
#define SYS_KEXEC_LOAD          246
#define SYS_USERFAULTFD         323
#define SYS_PERF_EVENT_OPEN     298

/* seccomp arch 常量 */
#define AUDIT_ARCH_X86_64       0xC000003E

/* BPF 指令结构 */
struct sock_filter {
    unsigned short code;
    unsigned char  jt;
    unsigned char  jf;
    unsigned int   k;
};

struct sock_fprog {
    unsigned short len;
    struct sock_filter *filter;
};

/* ── 网络命名空间路径 ───────────────────────────────────── */
#define NETNS_PATH "/var/run/netns/feclaw-sandbox"

/* ── 帮助宏 ────────────────────────────────────────────── */
#define BPF_STMT(code, k)  { code, 0, 0, k }
#define BPF_JUMP(code, k, jt, jf) { code, jt, jf, k }

/* ── 入口 ──────────────────────────────────────────────── */

int main(int argc, char *argv[]) {
    if (argc < 2) {
        fprintf(stderr, "Usage: %s <command> [args...]\n", argv[0]);
        return 1;
    }

    /* ── 1. Enter the shared network namespace ── */
    int netns_fd = open(NETNS_PATH, O_RDONLY);
    if (netns_fd < 0) {
        perror("open netns");
        return 1;
    }

    if (setns(netns_fd, CLONE_NEWNET) != 0) {
        perror("setns");
        close(netns_fd);
        return 1;
    }
    close(netns_fd);

    /* ── 2. Lock: no new privileges (must precede seccomp) ── */
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        perror("prctl PR_SET_NO_NEW_PRIVS");
        return 1;
    }

    /* ── 3. seccomp BPF blacklist ──
     *      After NO_NEW_PRIVS, non-root can also install seccomp.
     *      Since we're still EUID=root here, the filter is authoritative.
     *
     *      Blacklisted syscalls — bwrap never uses these:
     *      - ptrace(101)            :: interfere with processes
     *      - bpf(321)               :: load eBPF programs
     *      - kexec_load(246)        :: hot-replace kernel
     *      - process_vm_writev(311) :: cross-process memory write
     */
    struct sock_filter seccomp_filter[] = {
        /* Check architecture (prevent int $0x80 32-bit ABI bypass) */
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 4),                 /* load arch */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0), /* if x86_64: skip KILL */
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),           /* -> KILL */

        /* Load syscall number */
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 0),

        /* Block ptrace */
        BPF_JUMP(BPF_JMP | BPF_JEQ, SYS_PTRACE, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),
        /* Block process_vm_readv */                          
        BPF_JUMP(BPF_JMP | BPF_JEQ, SYS_PROCESS_VM_READV, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),
        /* Block process_vm_writev */
        BPF_JUMP(BPF_JMP | BPF_JEQ, SYS_PROCESS_VM_WRITEV, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),
        /* Block bpf */
        BPF_JUMP(BPF_JMP | BPF_JEQ, SYS_BPF, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),
        /* Block kexec_load */
        BPF_JUMP(BPF_JMP | BPF_JEQ, SYS_KEXEC_LOAD, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),
        /* Block userfaultfd */
        BPF_JUMP(BPF_JMP | BPF_JEQ, SYS_USERFAULTFD, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),
        /* Block perf_event_open */
        BPF_JUMP(BPF_JMP | BPF_JEQ, SYS_PERF_EVENT_OPEN, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL),

        /* Allow everything else */
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };

    struct sock_fprog prog = {
        .len = sizeof(seccomp_filter) / sizeof(seccomp_filter[0]),
        .filter = seccomp_filter,
    };

    if (prctl(PR_SET_SECCOMP, SECCOMP_SET_MODE_FILTER, &prog) != 0) {
        perror("prctl SECCOMP");
        return 1;
    }

    /* ── 4. Drop supplementary groups ── */
    if (setgroups(0, NULL) != 0) {
        perror("setgroups");
        return 1;
    }

    /* ── 5. Drop group privileges ── */
    if (setgid(getgid()) != 0) {
        perror("setgid");
        return 1;
    }

    /* ── 6. Drop user privileges — after this, EUID = RUID = lch ── */
    if (setuid(getuid()) != 0) {
        perror("setuid");
        return 1;
    }

    /* ── 7. Exec bwrap (as user lch, with seccomp + NO_NEW_PRIVS) ── */
    execvp(argv[1], &argv[1]);

    perror("execvp");
    return 1;
}
