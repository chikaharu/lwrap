// cat - concatenate files to stdout. Subset: files, "-" = stdin, no options.
#include "mini.h"
static char buf[65536];
static int pump(int fd){
  long n;
  while((n = sys_read(fd, buf, sizeof buf)) > 0) sys_write(1, buf, n);
  return n < 0 ? -1 : 0;
}
int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 2){ pump(0); return 0; }
  int rc = 0;
  for(int i=1;i<argc;i++){
    if(s_eq(argv[i], "-")){ if(pump(0) < 0) rc = 1; continue; }
    long fd = sys_open(argv[i], 0, 0);
    if(fd < 0){ out(2,"cat: cannot open: "); out(2, argv[i]); out(2,"\n"); rc = 1; continue; }
    if(pump((int)fd) < 0){ out(2,"cat: "); out(2, argv[i]); out(2,": Is a directory\n"); rc = 1; }
    sys_close((int)fd);
  }
  return rc;
}
