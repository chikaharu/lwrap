#!/usr/bin/env python3
# sf_builder.py -- S-function builder for lwrap (Link-theory edition)
#
# The Simulink S-Function Builder takes a block declaration
# (inputs / outputs / parameters / states) plus processing code and
# generates the wrapper (the S-function) that glues the block into
# Simulink.  Here the "block" is a POLE of Link theory: the pole
# declares its interface (argv / env / fds in, stdout / exit code
# out, parameters such as rootfs / uid / workdir), and the builder
# generates the EDGES -- the named, ordered syscall steps that glue
# the outside world to the inside of the room -- and emits a static,
# -nostdlib ELF called "lwrap" (bwrap rewritten in edge notation).
#
# Input : a pole spec (JSON).  See spec_lwrap.json.
# Output: lwrap_gen.c  (generated C, raw syscalls only)
#         lwrap        (static ELF, no interpreter, no libc)
#
# The generated program is NOT hand-written lwrap: every syscall
# step in it is emitted from one entry of the spec's "edges" list,
# and the order constraints between edges are checked here, in the
# builder, before any C is produced.

import json
import subprocess
import sys
import os

# ------------------------------------------------------------------
# Edge catalogue: name -> (phase, generator key)
# Phase order is the only legal order; the builder rejects a spec
# whose edges are not in phase order.  "exec_cmd" must be last.
# ------------------------------------------------------------------
EDGE_PHASES = {
    "unshare_user":       10,   # unshare(CLONE_NEWUSER)
    "deny_setgroups":     20,   # write "deny" -> /proc/self/setgroups
    "write_uid_map":      30,   # write "inner outer 1" -> /proc/self/uid_map
    "write_gid_map":      40,   # same for gid_map
    "unshare_mount":      50,   # unshare(CLONE_NEWNS)
    "unshare_net":        55,   # unshare(CLONE_NEWNET) + loopback up (optional)
    "unshare_pid":        60,   # unshare(CLONE_NEWPID) + fork (optional edge)
    "mount_private_root": 70,   # mount(NULL,"/",MS_REC|MS_PRIVATE)
    "bind_rootfs":        80,   # mount(rootfs, rootfs, MS_BIND|MS_REC)
    "mount_proc":         90,   # mount("proc", rootfs/proc)   (optional edge)
    "bind_device":        95,   # bind host device nodes into rootfs/dev (optional)
    "chroot_rootfs":     100,   # chroot(rootfs)
    "chdir_work":        110,   # chdir(workdir)
    "pin_cpus":          115,   # sched_setaffinity from --cpus (optional edge)
    "open_parking":      116,   # open the run's lifetime parking (holder only)
    "spawn_timer":       117,   # fork + exec the parking's writer (holder only)
    "spawn_cmd":         118,   # fork + setsid + exec the command (holder only)
    "exec_cmd":          120,   # execve(cmd) with /bin,/usr/bin search
    "hold_scope":        120,   # terminal: block in wait4, load on flags (holder only)
}

REQUIRED_EDGES = ["exec_cmd"]


def fail(msg):
    sys.stderr.write("sf_builder: %s\n" % msg)
    sys.exit(1)


def validate(spec):
    pole = spec.get("pole")
    if not pole or "name" not in pole:
        fail("spec has no pole.name")
    edges = spec.get("edges")
    if not edges:
        fail("spec has no edges list")
    names = []
    for e in edges:
        n = e["name"]
        if n not in EDGE_PHASES:
            fail("unknown edge %r (not in the edge catalogue)" % n)
        names.append(n)
    # Exactly one terminal edge, in last position: exec_cmd (the
    # process becomes the command) or hold_scope (the process
    # stays and holds a lifetime scope for two children).
    terminal = names[-1]
    if terminal not in ("exec_cmd", "hold_scope"):
        fail("last edge must be a terminal edge "
             "(exec_cmd or hold_scope)")
    if "exec_cmd" in names and terminal != "exec_cmd":
        fail("exec_cmd must be the last edge")
    if terminal == "hold_scope":
        for r in ("open_parking", "spawn_timer", "spawn_cmd"):
            if r not in names:
                fail("hold_scope requires edge %r" % r)
    phases = [EDGE_PHASES[n] for n in names]
    if phases != sorted(phases):
        fail("edges are not in phase order: %s" % ", ".join(names))
    # dependency checks (the glue rules of the room)
    if "write_uid_map" in names and "unshare_user" not in names:
        fail("write_uid_map requires unshare_user before it")
    if "write_gid_map" in names and "deny_setgroups" not in names:
        fail("write_gid_map requires deny_setgroups before it")
    if "mount_proc" in names and "bind_rootfs" not in names:
        fail("mount_proc requires bind_rootfs before it")
    if "chroot_rootfs" in names and "bind_rootfs" not in names:
        fail("chroot_rootfs requires bind_rootfs before it")
    if "bind_device" in names and "bind_rootfs" not in names:
        fail("bind_device requires bind_rootfs before it")
    if "unshare_net" in names and "unshare_user" not in names:
        fail("unshare_net requires unshare_user before it "
             "(an unprivileged net namespace lives in a user ns)")
    return names


# ------------------------------------------------------------------
# C emission.  Fixed runtime (raw syscalls, string helpers) plus one
# generated step function per edge, called in spec order from cmain.
# ------------------------------------------------------------------

C_HEADER = r"""
/* GENERATED by sf_builder.py -- do not edit.
 * Pole : %(pole_name)s
 * Spec : %(spec_name)s
 * Edges: %(edge_names)s
 */
#if !defined(__x86_64__)
#error "lwrap generated code is x86_64 only"
#endif

typedef unsigned long u64;
typedef long i64;

#define SYS_read     0
#define SYS_write    1
#define SYS_open     2
#define SYS_close    3
#define SYS_ioctl    16
#define SYS_socket   41
#define SYS_mkdir    83
#define SYS_sched_setaffinity 203
#define SYS_fork     57
#define SYS_execve   59
#define SYS_exit     60
#define SYS_wait4    61
#define SYS_chdir    80
#define SYS_getuid   102
#define SYS_getgid   104
#define SYS_chroot   161
#define SYS_mount    165
#define SYS_unshare  272
#define SYS_pipe2    293

#define CLONE_NEWUSER 0x10000000
#define CLONE_NEWNS   0x00020000
#define CLONE_NEWNET  0x40000000
#define CLONE_NEWPID  0x20000000

#define MS_BIND      4096UL
#define MS_REC       16384UL
#define MS_PRIVATE   (1UL<<18)

static i64 sc1(i64 n, i64 a){ i64 r; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a):"rcx","r11","memory"); return r; }
static i64 sc2(i64 n, i64 a, i64 b){ i64 r; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a),"S"(b):"rcx","r11","memory"); return r; }
static i64 sc3(i64 n, i64 a, i64 b, i64 c){ i64 r; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a),"S"(b),"d"(c):"rcx","r11","memory"); return r; }
static i64 sc5(i64 n, i64 a, i64 b, i64 c, i64 d, i64 e){ i64 r; register i64 r10 __asm__("r10")=d; register i64 r8 __asm__("r8")=e; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a),"S"(b),"d"(c),"r"(r10),"r"(r8):"rcx","r11","memory"); return r; }

static u64 slen(const char *s){ u64 n=0; while(s[n]) n++; return n; }
static int seq(const char *a, const char *b){ while(*a && *a==*b){ a++; b++; } return *a==*b; }
static int spfx(const char *a, const char *b){ while(*b){ if(*a++!=*b++) return 0; } return 1; }
static void scat(char *dst, const char *a, const char *b){
    u64 i=0,j=0; while(a[i]){ dst[i]=a[i]; i++; } while(b[j]){ dst[i+j]=b[j]; j++; } dst[i+j]=0;
}
static void sput(char *dst, const char *a){ u64 i=0; while(a[i]){ dst[i]=a[i]; i++; } dst[i]=0; }
static char *sitoa(char *buf, long v){
    char tmp[24]; int i=0, j=0; int neg=0;
    if(v<0){ neg=1; v=-v; }
    if(v==0) tmp[i++]='0';
    while(v>0){ tmp[i++]='0'+(v%10); v/=10; }
    if(neg) buf[j++]='-';
    while(i>0) buf[j++]=tmp[--i];
    buf[j]=0; return buf;
}
static void eprint(const char *s){ sc3(SYS_write, 2, (i64)s, (i64)slen(s)); }

/* named failure: the edge that broke is printed with its errno */
static void edge_fail(const char *edge, i64 err){
    char num[24];
    eprint("lwrap: edge "); eprint(edge); eprint(" failed (errno=");
    eprint(sitoa(num, (long)(-err))); eprint(")\n");
    sc1(SYS_exit, 111);
}
static void edge_die(const char *edge, i64 ret){
    if(ret < 0) edge_fail(edge, ret);
}
static void write_file(const char *edge, const char *path, const char *data){
    i64 fd = sc2(SYS_open, (i64)path, 1 /*O_WRONLY*/);
    edge_die(edge, fd);
    i64 w = sc3(SYS_write, fd, (i64)data, (i64)slen(data));
    edge_die(edge, w);
    sc1(SYS_close, fd);
}

/* ---- parameters baked in from the pole spec ---- */
static const char *P_ROOTFS   = "%(p_rootfs)s";
static const char *P_WORKDIR  = "%(p_workdir)s";
static const long  P_UID      = %(p_uid)s;
static const long  P_GID      = %(p_gid)s;
static const int   P_PROC     = %(p_proc)s;
static const int   P_PID      = %(p_pid)s;
static const int   P_NET      = %(p_net)s;
static const char *P_CPUS     = "%(p_cpus)s";
static const char *P_DEVICES[] = { %(p_devices)s 0 };

/* ---- runtime state (filled by argv parsing) ---- */
static const char *g_rootfs;
static const char *g_workdir;
static int g_proc, g_pid, g_net;
static const char *g_cpus;
static const char *g_rtdev[16];
static int g_nrtdev;
static char **g_cmd;
static char g_procpath[1024];

/* ---- --view: compose a room's identity from DIR/.lwrap.lnk ----
 * No namespace operations happen here: read the room's Link
 * file, print the composed view (room / slot / role / binds /
 * soul / memory), exit.  Refusals are named on stderr, exit 65.
 * The .lwrap.lnk format is documented in LNK_FORMAT.md. */
#define VIEW_BUFSZ (1<<20)
#define VIEW_MAXBIND 64
#define VIEW_MAXREC 512
static char g_vbuf[VIEW_BUFSZ];
static const char *g_bspan[VIEW_MAXBIND];
static long g_blen[VIEW_MAXBIND];
static const char *g_dspan[VIEW_MAXREC];
static long g_dlen[VIEW_MAXREC];
static const char *g_pspan[VIEW_MAXREC];
static long g_plen[VIEW_MAXREC];

static void oprint(const char *s){ sc3(SYS_write, 1, (i64)s, (i64)slen(s)); }
static void owrite(const char *p, u64 n){ if(n) sc3(SYS_write, 1, (i64)p, (i64)n); }
static void oprintl(long v){ char b[24]; oprint(sitoa(b, v)); }

static void view_refuse(const char *dir, const char *what){
    eprint("lwrap: view: "); eprint(what);
    eprint(" ("); eprint(dir); eprint("/.lwrap.lnk)\n");
    sc1(SYS_exit, 65);
}
static long v_atoi(const char *p, const char *e){
    long v = 0;
    while(p < e && *p >= '0' && *p <= '9'){ v = v*10 + (*p - '0'); p++; }
    return v;
}
static int v_eq(const char *p, long n, const char *kw){
    u64 i = 0;
    while(kw[i]){ if((long)i >= n || p[i] != kw[i]) return 0; i++; }
    return (long)i == n;
}
static int v_kw(const char *p, long n, const char *kw){
    u64 i = 0;
    while(kw[i]){ if((long)i >= n || p[i] != kw[i]) return 0; i++; }
    return 1;
}

static void step_view(const char *dir){
    char path[1200];
    u64 dl = slen(dir);
    if(dl + 13 >= sizeof(path)) view_refuse(dir, "path too long");
    if(dl == 0 || dir[dl-1] != '/') scat(path, dir, "/.lwrap.lnk");
    else scat(path, dir, ".lwrap.lnk");
    i64 fd = sc2(SYS_open, (i64)path, 0 /*O_RDONLY*/);
    if(fd == -2) view_refuse(dir, "no .lwrap.lnk in room dir");
    if(fd < 0) view_refuse(dir, "cannot open");
    long total = 0;
    for(;;){
        if(total >= VIEW_BUFSZ) view_refuse(dir, "invalid: too large");
        i64 r = sc3(SYS_read, fd, (i64)(g_vbuf + total),
                    (i64)(VIEW_BUFSZ - total));
        if(r < 0) view_refuse(dir, "cannot read");
        if(r == 0) break;
        total += (long)r;
    }
    sc1(SYS_close, fd);

    const char *room = 0, *title = 0, *role = 0, *soul = 0;
    long rooml = 0, titlel = 0, rolel = 0, soull = -1, slot = -1;
    long nbind = 0, nrec = -1, mtotal = 0;
    long pos = 0;
    int seen_end = 0;
    while(pos < total){
        long le = pos;
        while(le < total && g_vbuf[le] != '\n') le++;
        const char *lp = g_vbuf + pos;
        long ln = le - pos;
        long next = (le < total) ? le + 1 : total;
        if(pos == 0){
            if(!v_eq(lp, ln, "LWRAP-LNK 1"))
                view_refuse(dir, "invalid: bad magic");
        } else if(v_kw(lp, ln, "room: ")){
            room = lp + 6; rooml = ln - 6;
        } else if(v_kw(lp, ln, "title: ")){
            title = lp + 7; titlel = ln - 7;
        } else if(v_kw(lp, ln, "slot: ")){
            slot = v_atoi(lp + 6, lp + ln);
        } else if(v_kw(lp, ln, "role: ")){
            role = lp + 6; rolel = ln - 6;
        } else if(v_kw(lp, ln, "bind: ")){
            if(nbind >= VIEW_MAXBIND)
                view_refuse(dir, "invalid: too many binds");
            g_bspan[nbind] = lp + 6; g_blen[nbind] = ln - 6; nbind++;
        } else if(v_kw(lp, ln, "soul: ")){
            long n = v_atoi(lp + 6, lp + ln);
            if(next + n >= total || g_vbuf[next + n] != '\n')
                view_refuse(dir, "invalid: soul payload");
            soul = g_vbuf + next; soull = n;
            pos = next + n + 1;
            continue;
        } else if(v_kw(lp, ln, "memory: ")){
            nrec = v_atoi(lp + 8, lp + ln);
            if(nrec < 0 || nrec > VIEW_MAXREC)
                view_refuse(dir, "invalid: record count");
            pos = next;
            for(long k = 0; k < nrec; k++){
                if(pos >= total)
                    view_refuse(dir, "invalid: records truncated");
                long re = pos;
                while(re < total && g_vbuf[re] != '\n') re++;
                const char *rp = g_vbuf + pos;
                long rn = re - pos;
                if(!v_kw(rp, rn, "record: "))
                    view_refuse(dir, "invalid: record header");
                long sp = rn - 1;
                while(sp > 8 && rp[sp] != ' ') sp--;
                if(rp[sp] != ' ')
                    view_refuse(dir, "invalid: record header");
                long n = v_atoi(rp + sp + 1, rp + rn);
                long pay = (re < total) ? re + 1 : total;
                if(pay + n >= total || g_vbuf[pay + n] != '\n')
                    view_refuse(dir, "invalid: record payload");
                g_dspan[k] = rp + 8; g_dlen[k] = sp - 8;
                g_pspan[k] = g_vbuf + pay; g_plen[k] = n;
                mtotal += n;
                pos = pay + n + 1;
            }
            continue;
        } else if(v_eq(lp, ln, "end")){
            seen_end = 1;
            break;
        } else if(ln == 0){
            /* tolerate blank lines */
        } else {
            view_refuse(dir, "invalid: unknown line");
        }
        pos = next;
    }
    if(!seen_end || !room || slot < 0 || soull < 0 || nrec < 0)
        view_refuse(dir, "invalid: incomplete");

    oprint("room: "); owrite(room, (u64)rooml); oprint("\n");
    if(title){ oprint("title: "); owrite(title, (u64)titlel); oprint("\n"); }
    oprint("slot: "); oprintl(slot); oprint("\n");
    if(role){ oprint("role: "); owrite(role, (u64)rolel); oprint("\n"); }
    oprint("binds: "); oprintl(nbind); oprint("\n");
    for(long k = 0; k < nbind; k++){
        oprint("  "); owrite(g_bspan[k], (u64)g_blen[k]); oprint("\n");
    }
    oprint("soul: "); oprintl(soull); oprint(" bytes\n");
    owrite(soul, (u64)soull); oprint("\n");
    oprint("memory: "); oprintl(nrec); oprint(" records, ");
    oprintl(mtotal); oprint(" bytes\n");
    oprint("record-dates: ");
    for(long k = 0; k < nrec; k++){
        if(k) oprint(", ");
        owrite(g_dspan[k], (u64)g_dlen[k]);
    }
    oprint("\n");
    for(long k = 0; k < nrec; k++) owrite(g_pspan[k], (u64)g_plen[k]);
    oprint("\n");
}

"""

C_STEP = {}

C_STEP["unshare_user"] = r"""
/* Edge unshare_user, with the measured constraint of this cell:
 * a process may NOT write its own uid_map/gid_map here (EPERM,
 * verified against util-linux unshare as well).  So, like bwrap,
 * the builder generates a parent/child pair: the child unshares,
 * the PARENT performs the map edges (deny_setgroups, write_uid_map,
 * write_gid_map -- emitted as parent_* helpers by those edges, in
 * spec order), then releases the child and propagates its exit. */
static void write_file_for(const char *edge, i64 pid, const char *leaf,
                           const char *data){
    char path[128], pb[24];
    scat(path, "/proc/", sitoa(pb, (long)pid));
    { u64 n = slen(path); scat(path+n, "/", leaf); }
    write_file(edge, path, data);
}
%(map_helpers)s
static void step_unshare_user(void){
    int ready[2], go[2];   /* pipe2 writes 32-bit fds; i64 here corrupts [1] */
    edge_die("unshare_user", sc2(SYS_pipe2, (i64)ready, 0));
    edge_die("unshare_user", sc2(SYS_pipe2, (i64)go, 0));
    i64 pid = sc1(SYS_fork, 0);
    edge_die("unshare_user", pid);
    if(pid == 0){
        sc1(SYS_close, ready[0]); sc1(SYS_close, go[1]);
        edge_die("unshare_user", sc1(SYS_unshare, CLONE_NEWUSER));
        char b = 'r';
        sc3(SYS_write, ready[1], (i64)&b, 1);      /* tell parent: ns exists */
        sc3(SYS_read, go[0], (i64)&b, 1);          /* wait for the maps */
        return;
    }
    sc1(SYS_close, ready[1]); sc1(SYS_close, go[0]);
    char b;
    sc3(SYS_read, ready[0], (i64)&b, 1);
%(parent_map_calls)s
    sc3(SYS_write, go[1], (i64)"g", 1);
    i64 st = 0;
    sc5(SYS_wait4, pid, (i64)&st, 0, 0, 0);
    if((st & 0x7f) == 0) sc1(SYS_exit, (st >> 8) & 0xff);
    sc1(SYS_exit, 128 + (st & 0x7f));
}
"""

# The three map edges do not run in the child; the builder emits them
# as parent-side helpers, called from step_unshare_user in spec order.
MAP_HELPERS = {
    "deny_setgroups": r"""
static void parent_deny_setgroups(i64 pid){
    /* a missing setgroups file is not fatal; gid_map will name itself */
    char path[128], pb[24];
    scat(path, "/proc/", sitoa(pb, (long)pid));
    { u64 n = slen(path); scat(path+n, "/", "setgroups"); }
    i64 fd = sc2(SYS_open, (i64)path, 1);
    if(fd >= 0){ sc3(SYS_write, fd, (i64)"deny", 4); sc1(SYS_close, fd); }
}
""",
    "write_uid_map": r"""
static void parent_write_uid_map(i64 pid){
    char buf[64], a[24], b[24];
    i64 outer = sc1(SYS_getuid, 0);
    scat(buf, sitoa(a, P_UID), " ");
    { u64 n = slen(buf); scat(buf+n, sitoa(b, (long)outer), " 1\n"); }
    write_file_for("write_uid_map", pid, "uid_map", buf);
}
""",
    "write_gid_map": r"""
static void parent_write_gid_map(i64 pid){
    char buf[64], a[24], b[24];
    i64 outer = sc1(SYS_getgid, 0);
    scat(buf, sitoa(a, P_GID), " ");
    { u64 n = slen(buf); scat(buf+n, sitoa(b, (long)outer), " 1\n"); }
    write_file_for("write_gid_map", pid, "gid_map", buf);
}
""",
}

# These edges are folded into step_unshare_user (see above); they get
# no step of their own in the child sequence.
FOLDED_INTO_UNSHARE_USER = ["deny_setgroups", "write_uid_map", "write_gid_map"]

C_STEP["deny_setgroups"] = ""   # emitted as a parent_* helper instead
C_STEP["write_uid_map"] = ""
C_STEP["write_gid_map"] = ""


C_STEP["unshare_mount"] = r"""
static void step_unshare_mount(void){
    edge_die("unshare_mount", sc1(SYS_unshare, CLONE_NEWNS));
}
"""

C_STEP["unshare_net"] = r"""
static void step_unshare_net(void){
    if(!g_net) return;                /* optional edge: --net switches it on */
    edge_die("unshare_net", sc1(SYS_unshare, CLONE_NEWNET));
    /* bring loopback up: socket + ioctl(SIOCSIFFLAGS) on "lo" */
    i64 fd = sc3(SYS_socket, 2 /*AF_INET*/, 2 /*SOCK_DGRAM*/, 0);
    edge_die("unshare_net", fd);
    char ifreq[40];
    for(int i = 0; i < 40; i++) ifreq[i] = 0;
    ifreq[0] = 'l'; ifreq[1] = 'o';
    *(short *)(ifreq + 16) = 0x1 | 0x40;      /* IFF_UP | IFF_RUNNING */
    edge_die("unshare_net", sc3(SYS_ioctl, fd, 0x8914 /*SIOCSIFFLAGS*/,
                                (i64)ifreq));
    sc1(SYS_close, fd);
}
"""

C_STEP["unshare_pid"] = r"""
static void step_unshare_pid(void){
    if(!g_pid) return;               /* optional edge: --pid switches it on */
    edge_die("unshare_pid", sc1(SYS_unshare, CLONE_NEWPID));
    i64 pid = sc1(SYS_fork, 0);
    edge_die("unshare_pid", pid);
    if(pid > 0){                      /* parent: wait, propagate the exit code */
        i64 st = 0;
        sc5(SYS_wait4, pid, (i64)&st, 0, 0, 0);
        if((st & 0x7f) == 0) sc1(SYS_exit, (st >> 8) & 0xff);
        sc1(SYS_exit, 128 + (st & 0x7f));
    }
    /* child falls through: it is pid 1 of the new namespace */
}
"""

C_STEP["mount_private_root"] = r"""
static void step_mount_private_root(void){
    edge_die("mount_private_root",
        sc5(SYS_mount, (i64)"none", (i64)"/", 0, MS_REC|MS_PRIVATE, 0));
}
"""

C_STEP["bind_rootfs"] = r"""
static void step_bind_rootfs(void){
    edge_die("bind_rootfs",
        sc5(SYS_mount, (i64)g_rootfs, (i64)g_rootfs, 0, MS_BIND|MS_REC, 0));
}
"""

C_STEP["mount_proc"] = r"""
static void step_mount_proc(void){
    if(!g_proc) return;               /* optional edge: --proc switches it on */
    scat(g_procpath, g_rootfs, "/proc");
    edge_die("mount_proc",
        sc5(SYS_mount, (i64)"proc", (i64)g_procpath, (i64)"proc", 0, 0));
}
"""

C_STEP["bind_device"] = r"""
static void bind_one_device(const char *dev){
    /* target: <rootfs>/dev/<basename(dev)>; create the mount
     * point file, then bind the host device node over it.  A
     * device that does not exist on the host fails by name. */
    char dir[1200], tgt[1200];
    scat(dir, g_rootfs, "/dev");
    sc2(SYS_mkdir, (i64)dir, 0755);           /* EEXIST is fine */
    const char *base = dev;
    for(const char *p = dev; *p; p++) if(*p == '/') base = p + 1;
    u64 n = slen(dir);
    if(n + 1 + slen(base) >= sizeof(tgt)) edge_fail("bind_device", -36);
    scat(tgt, dir, "/"); scat(tgt + n + 1, base, "");
    i64 fd = sc3(SYS_open, (i64)tgt, 0x41 /*O_CREAT|O_WRONLY*/, 0600);
    if(fd >= 0) sc1(SYS_close, fd);
    edge_die("bind_device",
        sc5(SYS_mount, (i64)dev, (i64)tgt, 0, MS_BIND, 0));
}
static void step_bind_device(void){
    for(int i = 0; P_DEVICES[i]; i++) bind_one_device(P_DEVICES[i]);
    for(int i = 0; i < g_nrtdev; i++) bind_one_device(g_rtdev[i]);
}
"""

C_STEP["chroot_rootfs"] = r"""
static void step_chroot_rootfs(void){
    edge_die("chroot_rootfs", sc1(SYS_chroot, (i64)g_rootfs));
}
"""

C_STEP["chdir_work"] = r"""
static void step_chdir_work(void){
    edge_die("chdir_work", sc1(SYS_chdir, (i64)g_workdir));
}
"""

C_STEP["pin_cpus"] = r"""
static long cpu_num(const char **pp){
    long v = 0;
    while(**pp >= '0' && **pp <= '9'){ v = v * 10 + (**pp - '0'); (*pp)++; }
    return v;
}
static void step_pin_cpus(void){
    const char *s = g_cpus;
    if(!s || !*s) return;             /* optional edge: --cpus LIST */
    u64 mask = 0;
    const char *p = s;
    while(*p){
        if(*p < '0' || *p > '9'){
            eprint("lwrap: edge pin_cpus failed (bad cpu list)\n");
            sc1(SYS_exit, 111);
        }
        long a = cpu_num(&p), b = a;
        if(*p == '-'){ p++; b = cpu_num(&p); }
        for(long k = a; k <= b && k < 64; k++) mask |= (1ULL << k);
        if(*p == ',') p++;
        else if(*p) {
            eprint("lwrap: edge pin_cpus failed (bad cpu list)\n");
            sc1(SYS_exit, 111);
        }
    }
    if(mask)
        edge_die("pin_cpus",
            sc3(SYS_sched_setaffinity, 0, 8, (i64)&mask));
}
"""

C_STEP["exec_cmd"] = r"""
static char *g_envp[] = {
    "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME=/root",
    "TERM=xterm",
    0
};
static void step_exec_cmd(void){
    const char *c0 = g_cmd[0];
    if(c0[0] == '/'){
        edge_die("exec_cmd", sc3(SYS_execve, (i64)c0, (i64)g_cmd, (i64)g_envp));
        return;
    }
    static const char *dirs[] = { "/bin/", "/usr/bin/", "/sbin/", "/usr/sbin/", 0 };
    char buf[1024];
    for(int i = 0; dirs[i]; i++){
        scat(buf, dirs[i], c0);
        i64 r = sc3(SYS_execve, (i64)buf, (i64)g_cmd, (i64)g_envp);
        if(r != -2 /*ENOENT*/) edge_die("exec_cmd", r);
    }
    eprint("lwrap: edge exec_cmd failed (command not found)\n");
    sc1(SYS_exit, 127);
}
"""

C_STEP["open_parking"] = r"""
/* ---- lifetime scope state --------------------------------------
 * The scope is an event scope built from parkings: two small
 * text ledgers inside the room under /park --
 *   lifetime: token / limit / count / closed   (the timer's)
 *   death:    token / pid / status             (the watcher's)
 * Every event in the scope is a Store into one of them. The
 * holder's only verb is the event Load: it waits (poll with
 * no timeout -- a wait, not a look) on two fds, an inotify
 * watch on /park (a Store's CLOSE_WRITE is what returns) and
 * a signalfd for SIGCHLD; when the Load returns, the signal
 * and its content arrive in the same act, because the next
 * thing the holder does is load the parkings and branch on
 * what it finds. wait4 survives only as reaping, and inside
 * the watcher, where loading the command's death and parking
 * it as a status is that child's whole work.
 * The holder is invoked lwrap-style:  holder -- SECS TOKEN CMD...
 * so g_cmd = { SECS, TOKEN, CMD... } after cmain's parsing.
 * The limit is in the writer's ticks: 50 per second (the
 * timer's cadence is 20 ms, the writer's own choice). */
#define SYS_mkdir  83
#define SYS_kill   62
#define SYS_setsid 112
#define SYS_poll   7
#define SYS_sigmask 14
#define SYS_sigfd  289
#define SYS_inotify_init 294
#define SYS_inotify_watch 254
static const char *PARK_PATH = "/park/lifetime";
static const char *DEATH_PATH = "/park/death";
static i64 g_timer_pid, g_watch_pid;
static i64 g_ifd, g_sfd;
static char *scope_envp[] = {
    "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME=/root",
    "TERM=xterm",
    0
};
static char g_park[512];
static long g_park_n;
static int park_load(void){
    i64 fd = sc2(SYS_open, (i64)PARK_PATH, 0 /*O_RDONLY*/);
    if(fd < 0) return 0;
    i64 n = sc3(SYS_read, fd, (i64)g_park, 511);
    sc1(SYS_close, fd);
    if(n < 0) return 0;
    g_park[n] = 0; g_park_n = (long)n;
    return 1;
}
static void park_store(void){
    i64 fd = sc3(SYS_open, (i64)PARK_PATH,
                 0x241 /*O_WRONLY|O_CREAT|O_TRUNC*/, 0644);
    if(fd < 0) return;
    sc3(SYS_write, fd, (i64)g_park, (i64)g_park_n);
    sc1(SYS_close, fd);
}
static const char *park_field(const char *buf, const char *key){
    const char *p = buf;
    while(*p){
        if(spfx(p, key)) return p + slen(key);
        while(*p && *p != '\n') p++;
        if(*p == '\n') p++;
    }
    return 0;
}
static int park_closed(void){
    if(!park_load()) return 0;
    const char *v = park_field(g_park, "closed=");
    return v && *v == '1';
}
static void park_raise_closed(void){
    if(!park_load()) return;
    char *p = g_park;
    while(*p){
        if(spfx(p, "closed=")){ p[7] = '1'; park_store(); return; }
        while(*p && *p != '\n') p++;
        if(*p == '\n') p++;
    }
}
static char g_death[256];
static int death_load(void){
    i64 fd = sc2(SYS_open, (i64)DEATH_PATH, 0 /*O_RDONLY*/);
    if(fd < 0) return 0;
    i64 n = sc3(SYS_read, fd, (i64)g_death, 255);
    sc1(SYS_close, fd);
    if(n < 0) return 0;
    g_death[n] = 0;
    const char *t = park_field(g_death, "token=");
    if(!t) return 0;
    const char *want = g_cmd[1];
    u64 i = 0;
    while(want[i]){ if(t[i] != want[i]) return 0; i++; }
    return t[i] == '\n' || t[i] == 0;
}
static void death_park(i64 cpid, long status){
    char pb[24], sb[24];
    sitoa(pb, (long)cpid);
    if(status >= 0) sitoa(sb, status); else sb[0] = 0;
    char buf[256]; char *w = buf;
    const char *s;
    s = "token="; while(*s) *w++ = *s++;
    s = g_cmd[1]; while(*s) *w++ = *s++;
    *w++ = '\n';
    s = "pid="; while(*s) *w++ = *s++;
    s = pb; while(*s) *w++ = *s++;
    *w++ = '\n';
    s = "status="; while(*s) *w++ = *s++;
    s = sb; while(*s) *w++ = *s++;
    *w++ = '\n';
    *w = 0;
    i64 fd = sc3(SYS_open, (i64)DEATH_PATH,
                 0x241 /*O_WRONLY|O_CREAT|O_TRUNC*/, 0644);
    if(fd < 0) return;
    sc3(SYS_write, fd, (i64)buf, (i64)(w - buf));
    sc1(SYS_close, fd);
}
static i64 death_pid(void){
    if(!death_load()) return 0;
    const char *v = park_field(g_death, "pid=");
    if(!v) return 0;
    i64 n = 0;
    while(*v >= '0' && *v <= '9'){ n = n * 10 + (*v - '0'); v++; }
    return n;
}
static int death_status(long *out){
    if(!death_load()) return 0;
    const char *v = park_field(g_death, "status=");
    if(!v || !(*v >= '0' && *v <= '9')) return 0;
    long n = 0;
    while(*v >= '0' && *v <= '9'){ n = n * 10 + (*v - '0'); v++; }
    *out = n;
    return 1;
}
static void step_open_parking(void){
    if(!g_cmd[0] || !g_cmd[1] || !g_cmd[2]){
        eprint("lwrap: edge open_parking failed "
               "(usage: -- SECONDS TOKEN CMD...)\n");
        sc1(SYS_exit, 64);
    }
    sc2(SYS_mkdir, (i64)"/park", 0755);   /* may already exist */
    /* the event Load's two fds, born before any child:
     * SIGCHLD becomes readable data (signalfd), and every
     * Store into /park becomes a readable event (inotify) */
    static u64 chld_mask[2];
    chld_mask[0] = 1ULL << 16;            /* SIGCHLD = 17 */
    edge_die("open_parking",
             sc5(SYS_sigmask, 0 /*SIG_BLOCK*/,
                 (i64)chld_mask, 0, 8, 0));
    g_sfd = sc5(SYS_sigfd, -1, (i64)chld_mask, 8,
                0x80800 /*CLOEXEC|NONBLOCK*/, 0);
    edge_die("open_parking", g_sfd);
    g_ifd = sc1(SYS_inotify_init,
                0x80800 /*IN_CLOEXEC|IN_NONBLOCK*/);
    edge_die("open_parking", g_ifd);
    edge_die("open_parking",
             sc3(SYS_inotify_watch, g_ifd, (i64)"/park",
                 0x8 /*IN_CLOSE_WRITE*/));
    long secs = 0; const char *p = g_cmd[0];
    while(*p >= '0' && *p <= '9'){ secs = secs * 10 + (*p - '0'); p++; }
    char nb[24]; sitoa(nb, secs * 50);
    char *w = g_park;
    const char *s;
    s = "token="; while(*s) *w++ = *s++;
    s = g_cmd[1]; while(*s) *w++ = *s++;
    *w++ = '\n';
    s = "limit="; while(*s) *w++ = *s++;
    s = nb; while(*s) *w++ = *s++;
    *w++ = '\n';
    s = "count=0\nclosed=0\n"; while(*s) *w++ = *s++;
    *w = 0; g_park_n = (long)(w - g_park);
    i64 fd = sc3(SYS_open, (i64)PARK_PATH,
                 0x241 /*O_WRONLY|O_CREAT|O_TRUNC*/, 0644);
    edge_die("open_parking", fd);
    edge_die("open_parking",
             sc3(SYS_write, fd, (i64)g_park, (i64)g_park_n));
    sc1(SYS_close, fd);
    death_park(0, -1);   /* the death parking opens empty */
}
"""

C_STEP["spawn_timer"] = r"""
static void step_spawn_timer(void){
    i64 pid = sc1(SYS_fork, 0);
    edge_die("spawn_timer", pid);
    if(pid == 0){
        char *targv[3];
        targv[0] = "/resident/roomtimer";
        targv[1] = g_cmd[1];        /* its generation token */
        targv[2] = 0;
        sc3(SYS_execve, (i64)"/resident/roomtimer",
            (i64)targv, (i64)scope_envp);
        eprint("lwrap: edge spawn_timer failed "
               "(exec /resident/roomtimer)\n");
        sc1(SYS_exit, 127);
    }
    g_timer_pid = pid;
}
"""

C_STEP["spawn_cmd"] = r"""
static void step_spawn_cmd(void){
    i64 pid = sc1(SYS_fork, 0);
    edge_die("spawn_cmd", pid);
    if(pid == 0){
        /* the watcher: a death is not a Store, so this child
         * exists to convert it into one. It gives birth to the
         * command, parks the pid at once, then its one Load --
         * wait4 on its own child -- returns the death, which it
         * parks as a status (exit code, or 128 + signal) and
         * dies. The holder never waits on the command itself. */
        i64 cpid = sc1(SYS_fork, 0);
        if(cpid == 0){
            sc1(SYS_setsid, 0);   /* own group: kills take the tree */
            static u64 chld_mask[2];
            chld_mask[0] = 1ULL << 16;
            sc5(SYS_sigmask, 1 /*SIG_UNBLOCK*/,
                (i64)chld_mask, 0, 8, 0);
            char **cmd = &g_cmd[2];
            const char *c0 = cmd[0];
            if(c0[0] == '/'){
                sc3(SYS_execve, (i64)c0, (i64)cmd, (i64)scope_envp);
            } else {
                static const char *dirs[] = {
                    "/bin/", "/usr/bin/", "/sbin/", "/usr/sbin/", 0 };
                char buf[1024];
                for(int i = 0; dirs[i]; i++){
                    scat(buf, dirs[i], c0);
                    i64 r = sc3(SYS_execve, (i64)buf, (i64)cmd,
                                (i64)scope_envp);
                    if(r != -2 /*ENOENT*/) break;
                }
            }
            eprint("roomscope: exec_failed: "); eprint(c0);
            eprint("\n");
            sc1(SYS_exit, 127);
        }
        death_park(cpid, -1);          /* the pid, before the death */
        int cst = 0;
        sc5(SYS_wait4, cpid, (i64)&cst, 0, 0, 0);
        long sv;
        if((cst & 0x7f) == 0) sv = (cst >> 8) & 0xff;
        else                  sv = 128 + (cst & 0x7f);
        death_park(cpid, sv);          /* the death, as a Store */
        sc1(SYS_exit, 0);
    }
    g_watch_pid = pid;
}
"""

C_STEP["hold_scope"] = r"""
struct evfd { int fd; short ev, rev; };
static void reap(i64 pid, int *st){
    sc5(SYS_wait4, pid, (i64)st, 0, 0, 0);
}
static void kill_group_of(i64 cpid){
    if(cpid > 0){ sc2(SYS_kill, -cpid, 9); sc2(SYS_kill, cpid, 9); }
}
static void step_hold_scope(void){
    /* The event Load. The holder waits on two fds -- the
     * inotify watch on /park (Stores) and the signalfd
     * (child deaths as data) -- with poll and no timeout:
     * a wait, not a look. When the Load returns, the holder
     * loads the parkings and branches on their content:
     *   - death has a status: the command's death arrived as
     *     a Store. Kill the timer, raise closed in the
     *     lifetime parking (the room keeps the ledger), exit
     *     with the parked status.
     *   - lifetime is closed: the deadline. The command's pid
     *     comes from the death parking; kill its group, write
     *     the fired line, exit 124. (The watcher parks the
     *     kill itself, as status 137.)
     *   - the timer died with neither: timer_lost, exit 125.
     *   - anything else (a count Store, the pid Store): the
     *     Load returned, nothing branches -- load again.
     * wait4 below only reaps corpses; it is never the
     * doorbell. */
    int timer_dead = 0, watcher_dead = 0;
    for(;;){
        struct evfd pf[2];
        pf[0].fd = (int)g_ifd; pf[0].ev = 1; pf[0].rev = 0;
        pf[1].fd = (int)g_sfd; pf[1].ev = 1; pf[1].rev = 0;
        sc3(SYS_poll, (i64)pf, 2, -1);
        if(pf[0].rev){
            char drain[512];
            while(sc3(SYS_read, g_ifd, (i64)drain,
                      sizeof drain) > 0){}
        }
        if(pf[1].rev){
            char drain[512];
            while(sc3(SYS_read, g_sfd, (i64)drain,
                      sizeof drain) > 0){}
        }
        for(;;){
            int st = 0;
            i64 r = sc5(SYS_wait4, -1, (i64)&st, 1 /*WNOHANG*/, 0, 0);
            if(r <= 0) break;
            if(r == g_timer_pid) timer_dead = 1;
            if(r == g_watch_pid) watcher_dead = 1;
        }
        long sv;
        if(death_status(&sv)){
            int tst = 0;
            if(!timer_dead){
                sc2(SYS_kill, g_timer_pid, 9);
                reap(g_timer_pid, &tst);
            }
            if(!watcher_dead) reap(g_watch_pid, &tst);
            park_raise_closed();
            sc1(SYS_exit, (int)sv);
        }
        if(park_closed()){
            i64 cpid = death_pid();
            if(cpid > 0){
                int tst = 0;
                kill_group_of(cpid);
                if(!timer_dead){
                    sc2(SYS_kill, g_timer_pid, 9);
                    reap(g_timer_pid, &tst);
                }
                if(!watcher_dead) reap(g_watch_pid, &tst);
                eprint("@roomscope "); eprint(g_cmd[1]);
                eprint(" fired\n");
                sc1(SYS_exit, 124);
            }
            continue;   /* the pid Store is itself an event */
        }
        if(timer_dead){
            i64 cpid = death_pid();
            if(cpid > 0){
                int tst = 0;
                kill_group_of(cpid);
                if(!watcher_dead) reap(g_watch_pid, &tst);
                eprint("roomscope: timer_lost\n");
                sc1(SYS_exit, 125);
            }
            continue;
        }
    }
}
"""

C_MAIN = r"""
static void usage(void){
    eprint("usage: lwrap [--view DIR | -v DIR] [--root DIR] [--proc] [--pid] [--net] [--workdir DIR] [--cpus LIST] [--device PATH]... -- CMD...\n");
    sc1(SYS_exit, 64);
}

__attribute__((used)) long cmain(long *sp){
    long argc = sp[0];
    char **argv = (char **)&sp[1];
    if(argc >= 2 && (seq(argv[1], "--view") || seq(argv[1], "-v"))){
        if(argc < 3){
            eprint("usage: lwrap --view DIR\n");
            sc1(SYS_exit, 64);
        }
        step_view(argv[2]);
        sc1(SYS_exit, 0);
    }
    g_rootfs  = P_ROOTFS;
    g_workdir = P_WORKDIR;
    g_proc    = P_PROC;
    g_pid     = P_PID;
    g_net     = P_NET;
    g_cpus    = P_CPUS;
    g_nrtdev  = 0;
    long i = 1;
    for(; i < argc; i++){
        if(seq(argv[i], "--")){ i++; break; }
        else if(seq(argv[i], "--root") && i+1 < argc){ g_rootfs = argv[++i]; }
        else if(seq(argv[i], "--proc")){ g_proc = 1; }
        else if(seq(argv[i], "--pid")){ g_pid = 1; }
        else if(seq(argv[i], "--net")){ g_net = 1; }
        else if(seq(argv[i], "--cpus") && i+1 < argc){ g_cpus = argv[++i]; }
        else if(seq(argv[i], "--device") && i+1 < argc){
            if(g_nrtdev < 16) g_rtdev[g_nrtdev++] = argv[++i];
            else usage();
        }
        else if(seq(argv[i], "--workdir") && i+1 < argc){ g_workdir = argv[++i]; }
        else usage();
    }
    if(i >= argc) usage();
    g_cmd = &argv[i];

%(step_calls)s
    return 127; /* unreachable: exec_cmd does not return on success */
}

__attribute__((naked)) void _start(void){
    __asm__ volatile(
        "mov %rsp, %rdi\n"
        "call cmain\n"
        "mov %rax, %rdi\n"
        "mov $60, %rax\n"
        "syscall\n");
}
"""


def gen_c(spec):
    names = validate(spec)
    params = spec.get("params", {})
    pole = spec["pole"]
    subs = {
        "pole_name": pole["name"],
        "spec_name": spec.get("spec_name", "<inline>"),
        "edge_names": ", ".join(names),
        "p_rootfs": params.get("rootfs", "/"),
        "p_workdir": params.get("workdir", "/"),
        "p_uid": int(params.get("uid", 0)),
        "p_gid": int(params.get("gid", 0)),
        "p_proc": 1 if params.get("proc", False) else 0,
        "p_pid": 1 if params.get("pid", False) else 0,
        "p_net": 1 if params.get("net", False) else 0,
        "p_cpus": str(params.get("cpus", "")).replace('"', ""),
        "p_devices": "".join(
            '"%s", ' % str(d).replace('"', "")
            for d in params.get("devices", [])),
    }
    header = C_HEADER
    for k, v in subs.items():
        header = header.replace("%%(%s)s" % k, str(v))
    out = [header]
    for n in names:
        chunk = C_STEP[n]
        if n == "unshare_user":
            helpers = "".join(MAP_HELPERS[m] for m in names
                              if m in FOLDED_INTO_UNSHARE_USER)
            pcalls = "".join("    parent_%s(pid);\n" % m for m in names
                             if m in FOLDED_INTO_UNSHARE_USER)
            chunk = chunk.replace("%(map_helpers)s", helpers)
            chunk = chunk.replace("%(parent_map_calls)s", pcalls)
        out.append(chunk)
    call_lines = []
    for n in names:
        if n in FOLDED_INTO_UNSHARE_USER:
            call_lines.append(
                "    /* edge %s: run by the parent inside step_unshare_user */"
                % n)
        else:
            call_lines.append("    step_%s();" % n)
    calls = "\n".join(call_lines)
    out.append(C_MAIN.replace("%(step_calls)s", calls))
    return "".join(out)


def main(argv):
    if len(argv) < 2:
        fail("usage: sf_builder.py SPEC.json [--outdir DIR] [--no-build]")
    spec_path = argv[1]
    outdir = os.path.dirname(os.path.abspath(spec_path))
    build = True
    if "--outdir" in argv:
        outdir = argv[argv.index("--outdir") + 1]
    if "--no-build" in argv:
        build = False
    with open(spec_path) as f:
        spec = json.load(f)
    spec["spec_name"] = os.path.basename(spec_path)
    code = gen_c(spec)
    os.makedirs(outdir, exist_ok=True)
    cpath = os.path.join(outdir, "lwrap_gen.c")
    with open(cpath, "w") as f:
        f.write(code)
    print("sf_builder: pole %r -> %s (%d bytes of C)"
          % (spec["pole"]["name"], cpath, len(code)))
    print("sf_builder: edges: %s"
          % ", ".join(e["name"] for e in spec["edges"]))
    if build:
        elf = os.path.join(outdir, spec["pole"]["name"])
        cmd = ["gcc", "-nostdlib", "-static", "-Os", "-ffreestanding",
               "-fno-stack-protector", "-fno-pie", "-Wl,-e,_start",
               "-o", elf, cpath]
        print("sf_builder: build: %s" % " ".join(cmd))
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            sys.stderr.write(r.stderr)
            fail("gcc failed")
        print("sf_builder: built %s (%d bytes)"
              % (elf, os.path.getsize(elf)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
