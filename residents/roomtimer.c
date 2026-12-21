// roomtimer - the writer of one run's lifetime parking.
//
// The parking is a small text ledger inside the room at
// /park/lifetime: token / limit / count / closed. The holder
// opens it at the run's birth with count=0, closed=0. This
// timer is the only writer of count. Its rules are the
// parking rules:
//   - before parking, load and check: if the token is no
//     longer its generation, or closed already stands, or
//     count is not what it last parked (it has been
//     displaced), it dies silently -- a displaced tenant can
//     only learn of it from the mismatch;
//   - otherwise it advances count by one and overwrites
//     (parking is overwrite, and only while open);
//   - when count reaches limit it parks closed=1 -- the
//     update itself raises the "closed" flag -- and dies.
// The holder never polls this file. It blocks in wait4, and
// only when the timer dies does it load the parking and read
// the flag: closed means the deadline fired.
// Cadence is the writer's own choice: 20 ms per count.
// Usage: roomtimer TOKEN
#include "mini.h"

#define SYS_nanosleep 35
#define PARK_PATH "/park/lifetime"
#define CADENCE_MS 20

struct ts { i64 sec, nsec; };
static void nap(void){
  struct ts t = {0, CADENCE_MS * 1000 * 1000};
  sc2(SYS_nanosleep, (long)&t, 0);
}

static char pbuf[512];
static long plen;
static int load_park(void){
  long fd = sys_open(PARK_PATH, 0 /*O_RDONLY*/, 0);
  if(fd < 0) return 0;
  long n = sys_read((int)fd, pbuf, sizeof(pbuf) - 1);
  sys_close((int)fd);
  if(n < 0) return 0;
  plen = n; pbuf[n] = 0;
  return 1;
}
static int find_key(const char* key, const char** val){
  u64 kl = slen(key);
  const char* p = pbuf;
  while(*p){
    if(p[0] == key[0]){
      u64 i = 0; while(i < kl && p[i] == key[i]) i++;
      if(i == kl){ *val = p + kl; return 1; }
    }
    while(*p && *p != '\n') p++;
    if(*p == '\n') p++;
  }
  return 0;
}
static int get_u64(const char* key, u64* out){
  const char* v;
  if(!find_key(key, &v)) return 0;
  u64 x = 0;
  if(!(*v >= '0' && *v <= '9')) return 0;
  while(*v >= '0' && *v <= '9'){ x = x * 10 + (u64)(*v - '0'); v++; }
  *out = x; return 1;
}
static int token_is(const char* tok){
  const char* v;
  if(!find_key("token=", &v)) return 0;
  u64 i = 0;
  while(tok[i]){ if(v[i] != tok[i]) return 0; i++; }
  return v[i] == '\n' || v[i] == 0;
}

static char wbuf[512];
static void store_park(const char* tok, u64 limit, u64 count,
                       int closed){
  // Build the new content; park it only if it differs from
  // what is there (an identical park is idempotent: no
  // update, no flag).
  char* w = wbuf;
  const char* s;
  s = "token="; while(*s) *w++ = *s++;
  s = tok; while(*s) *w++ = *s++;
  *w++ = '\n';
  s = "limit="; while(*s) *w++ = *s++;
  { char t[24]; int i = 0; u64 x = limit;
    if(!x) t[i++] = '0';
    char r[24]; int j = 0; while(x){ r[j++] = '0' + (char)(x % 10); x /= 10; }
    while(j) t[i++] = r[--j]; t[i] = 0;
    s = t; while(*s) *w++ = *s++; }
  *w++ = '\n';
  s = "count="; while(*s) *w++ = *s++;
  { char t[24]; int i = 0; u64 x = count;
    if(!x) t[i++] = '0';
    char r[24]; int j = 0; while(x){ r[j++] = '0' + (char)(x % 10); x /= 10; }
    while(j) t[i++] = r[--j]; t[i] = 0;
    s = t; while(*s) *w++ = *s++; }
  *w++ = '\n';
  s = "closed="; while(*s) *w++ = *s++;
  *w++ = closed ? '1' : '0';
  *w++ = '\n';
  *w = 0;
  u64 wl = (u64)(w - wbuf);
  if(plen == (long)wl){
    u64 i = 0; while(i < wl && pbuf[i] == wbuf[i]) i++;
    if(i == wl) return;             /* identical: no update */
  }
  long fd = sys_open(PARK_PATH, 0x241 /*O_WRONLY|O_CREAT|O_TRUNC*/,
                     0644);
  if(fd < 0) sys_exit(0);           /* parking gone: scope gone */
  sys_write((int)fd, wbuf, wl);
  sys_close((int)fd);
}

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 2) die("roomtimer", "usage", "roomtimer TOKEN");
  const char* tok = argv[1];
  if(!load_park()) sys_exit(0);
  if(!token_is(tok)) sys_exit(0);   /* not my generation */
  u64 limit = 0, count = 0, closed = 0;
  if(!get_u64("limit=", &limit) || !get_u64("count=", &count)
     || !get_u64("closed=", &closed))
    sys_exit(0);
  if(closed) sys_exit(0);
  u64 mine = count;
  for(;;){
    nap();
    if(!load_park()) sys_exit(0);   /* parking gone */
    if(!token_is(tok)) sys_exit(0); /* displaced */
    u64 c2 = 0, cl2 = 0, l2 = 0;
    if(!get_u64("count=", &c2) || !get_u64("closed=", &cl2)
       || !get_u64("limit=", &l2))
      sys_exit(0);
    if(cl2) sys_exit(0);            /* already closed */
    if(c2 != mine) sys_exit(0);     /* someone else parked */
    limit = l2;
    mine++;
    int fin = mine >= limit;
    store_park(tok, limit, mine, fin);
    if(fin) sys_exit(0);            /* flag stands; work done */
  }
}
