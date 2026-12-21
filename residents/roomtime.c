// roomtime - the lifetime scope of one lwrap_run, as a resident.
//
// Born inside the room as its PID 1 (lwrap execs it in place of
// the user command). It gives birth to the real command as a
// child in its own session, then does exactly two things: count
// down the deadline, and watch the child die.
//
//   - Child dies first: roomtime dies with it, immediately
//     (10 ms poll grain), carrying the child's exit status
//     (128 + signal for a signal death). The rest of the
//     deadline is discarded -- the timer's life is bound to
//     the run's life, so there is nothing left to outlive.
//   - Deadline first: roomtime kills the child's whole process
//     group with SIGKILL, writes one fired line carrying the
//     server's per-run token to stderr, and exits 124 (the
//     GNU timeout code). The token is what separates a fired
//     124 from a command that exits 124 on its own.
//
// Usage: roomtime SECONDS TOKEN -- cmd argv...
#include "mini.h"

#define SYS_nanosleep 35
#define SYS_fork 57
#define SYS_execve 59
#define SYS_wait4 61
#define SYS_kill 62
#define SYS_setsid 112
#define SYS_clock_gettime 228

struct ts { i64 sec, nsec; };

static long sys_fork(void){ return sc1(SYS_fork, 0); }
static long sys_setsid(void){ return sc1(SYS_setsid, 0); }
static long sys_execve(const char* p, char** av, char** ev){
  return sc3(SYS_execve, (long)p, (long)av, (long)ev);
}
static long sys_wait4(long pid, int* status, int options){
  return sc4(SYS_wait4, pid, (long)status, options, 0);
}
static long sys_kill(long pid, long sig){ return sc2(SYS_kill, pid, sig); }
static void sys_nanosleep(struct ts* t){ sc2(SYS_nanosleep, (long)t, 0); }
static i64 now_ms(void){
  struct ts t; sc2(SYS_clock_gettime, 1 /* MONOTONIC */, (long)&t);
  return t.sec * 1000 + t.nsec / 1000000;
}

static int parse_secs(const char* s, i64* out){
  if(!*s) return 0;
  __int128 v = 0;
  while(*s){
    if(*s < '0' || *s > '9') return 0;
    v = v * 10 + (*s - '0');
    if(v > (__int128)86400 * 365) return 0;
    s++;
  }
  *out = (i64)v;
  return 1;
}

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  char** envp = (char**)&sp[1 + argc + 1];
  if(argc < 5 || !s_eq(argv[3], "--"))
    die("roomtime", "usage", "roomtime SECONDS TOKEN -- cmd argv...");
  i64 secs;
  if(!parse_secs(argv[1], &secs) || secs < 1)
    die("roomtime", "bad seconds", argv[1]);
  const char* token = argv[2];
  char** cmd = &argv[4];

  long child = sys_fork();
  if(child < 0) die("roomtime", "fork failed", 0);
  if(child == 0){
    sys_setsid();
    sys_execve(cmd[0], cmd, envp);
    out(2, "roomtime: exec_failed: "); out(2, cmd[0]); out(2, "\n");
    sys_exit(127);
  }

  i64 deadline = now_ms() + secs * 1000;
  int status = 0;
  for(;;){
    long r = sys_wait4(child, &status, 1 /* WNOHANG */);
    if(r == child){
      if((status & 0x7f) == 0) sys_exit((status >> 8) & 0xff);
      sys_exit(128 + (status & 0x7f));
    }
    if(now_ms() >= deadline){
      sys_kill(-child, 9);
      sys_kill(child, 9);
      sys_wait4(child, &status, 0);
      out(2, "@roomtime "); out(2, token); out(2, " fired\n");
      sys_exit(124);
    }
    struct ts nap = {0, 10 * 1000 * 1000};
    sys_nanosleep(&nap);
  }
}
