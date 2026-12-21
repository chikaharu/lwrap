// roomls - list a directory inside the room as TSV:
// one line per entry, "name<TAB>type<TAB>size". Types come from
// lstat: link / dir / file / other. Dot entries are skipped.
// The server sorts by name and rebuilds the JSON shape.
#include "resident.h"

static char dbuf[32768];
static unsigned char content[4 * 1024 * 1024];
static u64 clen;

static void c_s(const char* s){ while(*s && clen < sizeof(content)) content[clen++] = (unsigned char)*s++; }
static void c_u(u64 v){ char t[24]; int i=0; if(!v){ c_s("0"); return; } while(v){ t[i++]='0'+(char)(v%10); v/=10; } while(i && clen < sizeof(content)) content[clen++] = (unsigned char)t[--i]; }

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 2) die("roomls", "usage", "roomls PATH");
  const char* path = argv[1];
  struct kstat st; int flink = 0;
  int rc = walk_path(path, &st, &flink);
  if(rc == 2 || flink) die_escapes(path);
  if(rc == 1) die_not_found(path);
  if(xstat(path, &st) < 0) die_not_found(path);
  if(!M_ISDIR(st.mode)){ eb_reset(); eb_s("not_a_directory: "); eb_s(path); die_flush(); }
  long fd = sys_open(path, O_DIRECTORY_, 0);
  if(fd < 0) die_not_found(path);
  long n;
  clen = 0;
  while((n = sc3(SYS_getdents64, fd, (long)dbuf, sizeof dbuf)) > 0){
    long off = 0;
    while(off < n){
      char* rec = dbuf + off;
      unsigned short reclen = *(unsigned short*)(rec + 16);
      const char* nm = rec + 19;
      if(reclen == 0) break;
      off += reclen;
      if(nm[0] == '.' && (nm[1] == 0 || (nm[1] == '.' && nm[2] == 0))) continue;
      // build child path
      char child[4096]; u64 a = 0;
      const char* p = path;
      while(*p && a < sizeof(child) - 300) child[a++] = *p++;
      if(a == 0 || child[a-1] != '/') child[a++] = '/';
      const char* q = nm; while(*q && a < sizeof(child) - 2) child[a++] = *q++;
      child[a] = 0;
      struct kstat cst;
      const char* kind = "other"; u64 size = 0;
      if(xlstat(child, &cst) >= 0){
        size = (u64)cst.size;
        if(M_ISLNK(cst.mode)) kind = "link";
        else if(M_ISDIR(cst.mode)) kind = "dir";
        else if(M_ISREG(cst.mode)) kind = "file";
      }
      c_s(nm); c_s("\t"); c_s(kind); c_s("\t"); c_u(size); c_s("\n");
    }
  }
  sys_close((int)fd);
  hb_reset();
  emit_frame(content, clen);
  return 0;
}
