// roomget - read one file inside the room in a single open and
// return sha256 + kind + content in one LWRAPRES1 frame.
// Header: sha256=<hex>, kind=<t|b>, size=<n>. Content follows.
#include "resident.h"
#include "sha256.h"

#define CAP 262144
static unsigned char buf[CAP];

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 2) die("roomget", "usage", "roomget PATH");
  const char* path = argv[1];
  struct kstat st; int flink = 0;
  int rc = walk_path(path, &st, &flink);
  if(rc == 2 || flink) die_escapes(path);
  if(rc == 1) die_not_found(path);
  if(xstat(path, &st) < 0) die_not_found(path);
  if(M_ISDIR(st.mode)){
    eb_reset(); eb_s("not_a_file: "); eb_s(path);
    eb_s(" is a directory (use lwrap_ls)"); die_flush();
  }
  if(st.size > CAP){
    eb_reset(); eb_s("file_too_large: "); eb_s(path); eb_s(" is ");
    eb_i(st.size); eb_s(" bytes (cap 262144)"); die_flush();
  }
  long fd = sys_open(path, O_RDONLY_, 0);
  if(fd < 0) die_not_found(path);
  u64 total = 0;
  long r = read_all((int)fd, buf, CAP, &total);
  sys_close((int)fd);
  if(r == -1){
    eb_reset(); eb_s("file_too_large: "); eb_s(path); eb_s(" is ");
    eb_u(total); eb_s(" bytes (cap 262144)"); die_flush();
  }
  if(r < 0){ eb_reset(); eb_s("read_failed: "); eb_s(path); die_flush(); }
  char hex[65];
  sha256_once(buf, total, hex);
  int binary = 0;
  for(u64 i = 0; i < total; i++) if(buf[i] == 0){ binary = 1; break; }
  hb_reset();
  hb_kv_s("sha256", hex);
  hb_kv_s("kind", binary ? "b" : "t");
  hb_kv_u("size", total);
  emit_frame(buf, total);
  return 0;
}
