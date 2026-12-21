// mini.h - raw syscall layer for nostdlib static ELFs (x86-64)
typedef unsigned long u64; typedef long i64; typedef unsigned int u32;
#define SYS_read 0
#define SYS_write 1
#define SYS_open 2
#define SYS_close 3
#define SYS_fstat 5
#define SYS_lseek 8
#define SYS_exit 60
#define SYS_getdents64 217
#define SYS_newfstatat 262
static long sc1(long n, long a){ long r; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a):"rcx","r11","memory"); return r; }
static long sc2(long n, long a, long b){ long r; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a),"S"(b):"rcx","r11","memory"); return r; }
static long sc3(long n, long a, long b, long c){ long r; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a),"S"(b),"d"(c):"rcx","r11","memory"); return r; }
static long sc4(long n, long a, long b, long c, long d){ long r; register long r10 __asm__("r10")=d; __asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a),"S"(b),"d"(c),"r"(r10):"rcx","r11","memory"); return r; }
static void sys_exit(int code){ sc1(SYS_exit, code); __builtin_unreachable(); }
static long sys_read(int fd, void* buf, u64 n){ return sc3(SYS_read, fd, (long)buf, n); }
static long sys_write(int fd, const void* buf, u64 n){
  u64 done=0;
  while(done<n){
    long r = sc3(SYS_write, fd, (long)((const char*)buf+done), (long)(n-done));
    if(r<=0) return -1;
    done += (u64)r;
  }
  return (long)done;
}
static long sys_open(const char* path, long flags, long mode){ return sc3(SYS_open, (long)path, flags, mode); }
static void sys_close(int fd){ sc1(SYS_close, fd); }
static u64 slen(const char* s){ u64 n=0; while(s[n]) n++; return n; }
static int s_eq(const char* a, const char* b){ while(*a && *a==*b){ a++; b++; } return *a==*b; }
static void out(int fd, const char* s){ sys_write(fd, s, slen(s)); }
static void outn(int fd, const char* s, u64 n){ sys_write(fd, s, n); }
static void out_long(int fd, long v){
  char buf[24]; int i=23; buf[i]=0;
  if(v==0){ out(fd,"0"); return; }
  int neg = v<0; if(neg) v=-v;
  while(v){ buf[--i]='0'+(v%10); v/=10; }
  if(neg) buf[--i]='-';
  out(fd, buf+i);
}
static void die(const char* tool, const char* msg, const char* what){
  out(2, tool); out(2, ": "); out(2, msg); if(what){ out(2, ": "); out(2, what); } out(2, "\n"); sys_exit(1);
}
int start_main(long* sp);
__asm__(".globl _start\n_start:\n mov %rsp, %rdi\n call start_main\n mov %eax, %edi\n mov $60, %eax\n syscall\n");
