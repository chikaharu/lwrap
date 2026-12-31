/* Generic driver: one driver for every counter-carrying .so.
   It knows no per-library description, only the counter protocol:
   cc_counter / cc_store / cc_load. Data stays in the .so,
   address + counter travel. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <dlfcn.h>
#include <time.h>
typedef long (*counter_fn)(void);
typedef long (*store_fn)(const char*,long);
typedef const char *(*load_fn)(long,long*);
int main(int argc,char**argv){
    if(argc<2){ fprintf(stderr,"usage: generic_driver <lib.so>\n"); return 1; }
    void *h=dlopen(argv[1],RTLD_NOW);
    if(!h){ fprintf(stderr,"residual dlopen-failed %s\n",dlerror()); return 1; }
    counter_fn cc=(counter_fn)dlsym(h,"cc_counter");
    store_fn cs=(store_fn)dlsym(h,"cc_store");
    load_fn cl=(load_fn)dlsym(h,"cc_load");
    if(!cc||!cs||!cl){ fprintf(stderr,"residual counter-protocol-missing\n"); return 1; }
    printf("counter=%ld\n",cc());
    long c=cs("tanuki-data",11);
    printf("stored counter=%ld\n",c);
    long oc; const char *d=cl(c,&oc);
    printf("loaded counter=%ld data=%s\n",oc,d?d:"<stale>");
    d=cl(99,&oc);
    printf("stale load: %s counter=%ld\n",d?"ok":"residual stale-counter",oc);
    /* speed: store/load 10000 bytes, data stays in the .so */
    static char big[10000]; memset(big,'x',sizeof big);
    struct timespec a,b;
    clock_gettime(CLOCK_MONOTONIC,&a);
    for(int i=0;i<100000;i++){ long k=cs(big,sizeof big); cl(k,&oc); }
    clock_gettime(CLOCK_MONOTONIC,&b);
    double ms=(b.tv_sec-a.tv_sec)*1e3+(b.tv_nsec-a.tv_nsec)/1e6;
    printf("store+load 10000B: %.4f ms/call\n",ms/100000);
    return 0;
}
