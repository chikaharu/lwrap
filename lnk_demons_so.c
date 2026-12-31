/* LNK process-communication + virtual-memory demons as one
   counter-carrying .so. Data stays still; address + counter
   travel. No socket, no copy, no driver description. */
#include <string.h>
#include <stdlib.h>
#define MAX 256
static struct { char addr[64]; char *data; long counter; long bytes; } vm[MAX];
static long generation;
long cc_counter(void){ return generation; }
long vmem_store(const char *addr,const char *data,long n){
    int i; for(i=0;i<MAX;i++) if(!vm[i].addr[0]||!strcmp(vm[i].addr,addr)) break;
    if(i==MAX) return -1;
    strncpy(vm[i].addr,addr,63); vm[i].addr[63]=0;
    free(vm[i].data); vm[i].data=malloc(n+1);
    memcpy(vm[i].data,data,n); vm[i].data[n]=0;
    vm[i].bytes=n; vm[i].counter=++generation;
    return vm[i].counter;
}
const char *vmem_load(const char *addr,long want,long *out_counter,long *out_bytes){
    for(int i=0;i<MAX;i++) if(vm[i].addr[0]&&!strcmp(vm[i].addr,addr)){
        *out_counter=vm[i].counter; *out_bytes=vm[i].bytes;
        if(want>=0&&want!=vm[i].counter) return 0; /* stale */
        return vm[i].data;
    }
    *out_counter=-1; *out_bytes=0; return 0; /* unknown addr */
}
/* process communication: stage chain over still data.
   Each stage is an address; the pipe carries counters, the
   final load reads the last address. Status carries back. */
long ipc_pipe(const char **addrs,int n,long *counters){
    long last=-1;
    for(int i=0;i<n;i++){
        long c,b; const char *d=vmem_load(addrs[i],counters?counters[i]:-1,&c,&b);
        if(!d) return -1;
        last=c;
    }
    generation++;
    return last;
}
