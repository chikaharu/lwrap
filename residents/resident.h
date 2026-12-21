// resident.h - shared helpers for the lwrap file-tool residents.
// Built on mini.h (raw syscalls). A resident prints the current
// named-refusal text to stderr and exits 1 on refusal; on success
// it writes one LWRAPRES1 frame to stdout:
//   "LWRAPRES1 <header_len>\n" + header (key=value lines) + content
#include "mini.h"

#define SYS_mkdir 83
#define SYS_unlink 87
#define SYS_rename 82
#define O_RDONLY_ 0
#define O_WRONLY_ 1
#define O_RDWR_ 2
#define O_CREAT_ 0x40
#define O_TRUNC_ 0x200
#define O_APPEND_ 0x400
#define O_DIRECTORY_ 0x10000

struct kstat { u64 dev, ino, nlink; u32 mode, uid, gid, pad; u64 rdev; i64 size; i64 blksize, blocks; i64 atime, ansec, mtime, mnsec, ctime, cnsec; long res[3]; };
static long xlstat(const char* path, struct kstat* st){ return sc4(SYS_newfstatat, -100, (long)path, (long)st, 0x100); }
static long xstat(const char* path, struct kstat* st){ return sc4(SYS_newfstatat, -100, (long)path, (long)st, 0); }
#define M_ISLNK(m) (((m) & 0170000) == 0120000)
#define M_ISDIR(m) (((m) & 0170000) == 0040000)
#define M_ISREG(m) (((m) & 0170000) == 0100000)

// ---- stderr message builder (one line, then exit 1) ----
static char _eb[8192]; static u64 _ebn;
static void eb_reset(void){ _ebn = 0; }
static void eb_ch(char c){ if(_ebn < sizeof(_eb)-1) _eb[_ebn++] = c; }
static void eb_s(const char* s){ while(*s) eb_ch(*s++); }
static void eb_mem(const char* s, u64 n){ for(u64 i=0;i<n;i++) eb_ch(s[i]); }
static void eb_u(u64 v){ char t[24]; int i=0; if(!v){ eb_ch('0'); return; } while(v){ t[i++]='0'+(char)(v%10); v/=10; } while(i) eb_ch(t[--i]); }
static void eb_i(i64 v){ if(v<0){ eb_ch('-'); eb_u((u64)(-(v+1))+1); } else eb_u((u64)v); }
static void die_flush(void){ sys_write(2, _eb, _ebn); sys_write(2, "\n", 1); sys_exit(1); }

// ---- stdout frame header builder ----
static char _hb[65536]; static u64 _hbn;
static void hb_reset(void){ _hbn = 0; }
static void hb_ch(char c){ if(_hbn < sizeof(_hb)-1) _hb[_hbn++] = c; }
static void hb_s(const char* s){ while(*s) hb_ch(*s++); }
static void hb_u(u64 v){ char t[24]; int i=0; if(!v){ hb_ch('0'); return; } while(v){ t[i++]='0'+(char)(v%10); v/=10; } while(i) hb_ch(t[--i]); }
static void hb_i(i64 v){ if(v<0){ hb_ch('-'); hb_u((u64)(-(v+1))+1); } else hb_u((u64)v); }
static void hb_kv_s(const char* k, const char* v){ hb_s(k); hb_ch('='); hb_s(v); hb_ch('\n'); }
static void hb_kv_u(const char* k, u64 v){ hb_s(k); hb_ch('='); hb_u(v); hb_ch('\n'); }
static void hb_kv_i(const char* k, i64 v){ hb_s(k); hb_ch('='); hb_i(v); hb_ch('\n'); }
static void emit_frame(const unsigned char* content, u64 clen){
  char pre[40]; int i=0, j=0; u64 h = _hbn; char t[24];
  const char* magic = "LWRAPRES1 ";
  while(magic[j]) pre[i++] = magic[j++];
  if(!h) pre[i++]='0'; else { int n=0; while(h){ t[n++]='0'+(char)(h%10); h/=10; } while(n) pre[i++]=t[--n]; }
  pre[i++] = '\n';
  sys_write(1, pre, (u64)i);
  if(_hbn) sys_write(1, _hb, _hbn);
  if(clen) sys_write(1, content, clen);
}

// ---- path component walk ----
// Lstat-walk the components of an absolute room path.
// Returns 0: final component exists; *st_out is its lstat and
//   *final_link says whether the final component is a symlink.
// Returns 1: some component does not exist.
// Returns 2: a non-final component is a symlink.
static int walk_path(const char* path, struct kstat* st_out, int* final_link){
  static char pre[4096];
  *final_link = 0;
  if(path[0] == '/' && path[1] == 0){
    if(xlstat(path, st_out) < 0) return 1;
    if(M_ISLNK(st_out->mode)) *final_link = 1;
    return 0;
  }
  u64 len = slen(path);
  for(u64 i = 1; i <= len; i++){
    if(path[i] == '/' || path[i] == 0){
      u64 plen = i;
      if(plen >= sizeof(pre)) return 1;
      for(u64 k = 0; k < plen; k++) pre[k] = path[k];
      pre[plen] = 0;
      struct kstat st;
      if(xlstat(pre, &st) < 0) return 1;
      int is_final = (path[i] == 0);
      if(M_ISLNK(st.mode)){
        if(is_final){ *st_out = st; *final_link = 1; return 0; }
        return 2;
      }
      if(is_final){ *st_out = st; return 0; }
    }
  }
  return 1;
}

// Refusal shared by all residents: a symlink component in the path.
static void die_escapes(const char* norm){
  eb_reset(); eb_s("path_escapes_room: "); eb_s(norm);
  eb_s(" resolves outside the room"); die_flush();
}
static void die_not_found(const char* norm){
  eb_reset(); eb_s("file_not_found: "); eb_s(norm); die_flush();
}

// ---- io helpers ----
// Read fd to EOF into buf (cap bytes). Returns total bytes read,
// or -1 if the stream exceeded cap (buf holds the first cap bytes),
// or -2 on read error.
static long read_all(int fd, unsigned char* buf, u64 cap, u64* total_out){
  u64 total = 0;
  for(;;){
    if(total >= cap){
      char scratch[8192];
      long n = sys_read(fd, scratch, sizeof scratch);
      if(n < 0) return -2;
      if(n == 0){ *total_out = total; return (long)total; }
      total += (u64)n;
      // keep draining to learn the true total for the message
      while((n = sys_read(fd, scratch, sizeof scratch)) > 0) total += (u64)n;
      *total_out = total;
      return -1;
    }
    long n = sys_read(fd, buf + total, cap - total);
    if(n < 0) return -2;
    if(n == 0){ *total_out = total; return (long)total; }
    total += (u64)n;
  }
}

static int write_all_fd(int fd, const unsigned char* buf, u64 n){
  u64 done = 0;
  while(done < n){
    long r = sys_write(fd, buf + done, n - done);
    if(r <= 0) return -1;
    done += (u64)r;
  }
  return 0;
}

// Strict UTF-8 validation, matching what Python's utf-8 decoder
// accepts (no overlongs, no surrogates, max U+10FFFF).
static int utf8_valid(const unsigned char* s, u64 n){
  u64 i = 0;
  while(i < n){
    unsigned char c = s[i];
    if(c < 0x80){ i++; continue; }
    u32 cp; int extra;
    if(c >= 0xc2 && c <= 0xdf){ cp = c & 0x1f; extra = 1; }
    else if(c >= 0xe0 && c <= 0xef){ cp = c & 0x0f; extra = 2; }
    else if(c >= 0xf0 && c <= 0xf4){ cp = c & 0x07; extra = 3; }
    else return 0;
    if(i + (u64)extra >= n) return 0;  // continuation bytes must exist
    for(int k = 1; k <= extra; k++){
      unsigned char cc = s[i + (u64)k];
      if((cc & 0xc0) != 0x80) return 0;
      cp = (cp << 6) | (cc & 0x3f);
    }
    if(extra == 2){
      if(cp < 0x800) return 0;
      if(cp >= 0xd800 && cp <= 0xdfff) return 0;
    }
    if(extra == 3){
      if(cp < 0x10000 || cp > 0x10ffff) return 0;
    }
    i += (u64)extra + 1;
  }
  return 1;
}

// Python int(str) approximation: trims ASCII whitespace, optional
// sign, ASCII digits only (Python also accepts unicode digits and
// single underscores between digits; not reproduced). Saturates.
static int parse_py_int(const char* s, i64* out){
  while(*s==' '||*s=='\t'||*s=='\n'||*s=='\r'||*s=='\v'||*s=='\f') s++;
  int neg = 0;
  if(*s=='+') s++; else if(*s=='-'){ neg = 1; s++; }
  if(!(*s>='0'&&*s<='9')) return 0;
  __int128 v = 0;
  while(*s>='0'&&*s<='9'){
    v = v * 10 + (*s - '0');
    if(v > (__int128)4e18) v = (__int128)4e18;
    s++;
  }
  while(*s==' '||*s=='\t'||*s=='\n'||*s=='\r'||*s=='\v'||*s=='\f') s++;
  if(*s) return 0;
  if(neg) v = -v;
  if(v > (__int128)9223372036854775807LL) v = (__int128)9223372036854775807LL;
  if(v < -(__int128)9223372036854775807LL - 1) v = -(__int128)9223372036854775807LL - 1;
  *out = (i64)v;
  return 1;
}
