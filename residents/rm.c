// rm - remove a file inside the room, together with its
// .fold.json ledger if one exists. Directories are refused.
// Header: removed_bytes=<n>, fold_removed=<0|1>.
#include "resident.h"

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 2) die("rm", "usage", "rm PATH");
  const char* path = argv[1];
  struct kstat st; int flink = 0;
  int rc = walk_path(path, &st, &flink);
  if(rc == 2) die_escapes(path);
  if(rc == 1) die_not_found(path);
  if(flink){
    // The final component is a symlink: os.unlink removes the
    // link itself, while the reported size follows the link
    // (os.path.getsize). A broken link is file_not_found, a link
    // to a directory is not_a_file -- the Python semantics.
    struct kstat tst;
    if(xstat(path, &tst) < 0) die_not_found(path);
    if(M_ISDIR(tst.mode)){
      eb_reset(); eb_s("not_a_file: "); eb_s(path);
      eb_s(" is a directory"); die_flush();
    }
    st = tst;
  } else {
    if(xstat(path, &st) < 0) die_not_found(path);
    if(M_ISDIR(st.mode)){
      eb_reset(); eb_s("not_a_file: "); eb_s(path);
      eb_s(" is a directory"); die_flush();
    }
  }
  u64 size = (u64)st.size;
  if(sc2(SYS_unlink, (long)path, 0) < 0){
    eb_reset(); eb_s("unlink_failed: "); eb_s(path); die_flush();
  }
  static char fold[4106];
  u64 a = 0;
  while(path[a] && a < sizeof(fold) - 12){ fold[a] = path[a]; a++; }
  const char* suf = ".fold.json";
  while(*suf) fold[a++] = *suf++;
  fold[a] = 0;
  int fold_removed = 0;
  struct kstat fst;
  if(xlstat(fold, &fst) >= 0){
    if(sc2(SYS_unlink, (long)fold, 0) >= 0) fold_removed = 1;
  }
  hb_reset();
  hb_kv_u("removed_bytes", size);
  hb_kv_u("fold_removed", (u64)fold_removed);
  emit_frame(0, 0);
  return 0;
}
