// roomput - write stdin's bytes to a path inside the room.
// Parent directories are created component by component (a symlink
// component is refused as an escape). The write lands in a temp
// name in the same directory and is renamed into place, so a
// failed write never leaves a partial file. Cap 256 KiB.
#include "resident.h"

#define CAP 262144
#define SYS_mkdir_ 83
static unsigned char buf[CAP];

static void die_write_failed(const char* path){
  eb_reset(); eb_s("write_failed: "); eb_s(path); die_flush();
}

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 2) die("roomput", "usage", "roomput PATH < data");
  const char* path = argv[1];
  u64 total = 0;
  long r = read_all(0, buf, CAP, &total);
  if(r == -1){
    eb_reset(); eb_s("file_too_large: "); eb_u(total);
    eb_s(" bytes (cap 262144)"); die_flush();
  }
  if(r < 0) die_write_failed(path);
  // Parent components: create as needed, refuse symlinks.
  u64 len = slen(path);
  static char pre[4096];
  for(u64 i = 1; i < len; i++){
    if(path[i] == '/'){
      if(i >= sizeof(pre)) die_write_failed(path);
      for(u64 k = 0; k < i; k++) pre[k] = path[k];
      pre[i] = 0;
      struct kstat st;
      if(xlstat(pre, &st) >= 0){
        if(M_ISLNK(st.mode)){
          eb_reset(); eb_s("path_escapes_room: parent of "); eb_s(path);
          eb_s(" resolves outside the room"); die_flush();
        }
        if(!M_ISDIR(st.mode)){
          eb_reset(); eb_s("not_a_directory: "); eb_s(pre); die_flush();
        }
      } else {
        if(sc2(SYS_mkdir_, (long)pre, 0777) < 0 && xlstat(pre, &st) < 0)
          die_write_failed(path);
      }
    }
  }
  struct kstat st;
  if(xlstat(path, &st) >= 0){
    if(M_ISLNK(st.mode)){
      eb_reset(); eb_s("path_is_symlink: "); eb_s(path); die_flush();
    }
    if(M_ISDIR(st.mode)){
      eb_reset(); eb_s("not_a_file: "); eb_s(path);
      eb_s(" is a directory"); die_flush();
    }
  }
  static char tmp[4112];
  u64 a = 0;
  while(path[a] && a < sizeof(tmp) - 16){ tmp[a] = path[a]; a++; }
  const char* suf = ".lwrap-tmp";
  while(*suf) tmp[a++] = *suf++;
  tmp[a] = 0;
  long fd = sys_open(tmp, O_WRONLY_ | O_CREAT_ | O_TRUNC_, 0666);
  if(fd < 0) die_write_failed(path);
  if(write_all_fd((int)fd, buf, total) < 0){
    sys_close((int)fd); sc2(SYS_unlink, (long)tmp, 0); die_write_failed(path);
  }
  sys_close((int)fd);
  if(sc2(SYS_rename, (long)tmp, (long)path) < 0){
    sc2(SYS_unlink, (long)tmp, 0); die_write_failed(path);
  }
  return 0;
}
