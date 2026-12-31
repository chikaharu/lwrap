#include <stdio.h>
#include <string.h>
#include <dlfcn.h>
#include <time.h>
typedef long (*counter_fn)(void);
typedef long (*store_fn)(const char*,const char*,long);
typedef const char *(*load_fn)(const char*,long,long*,long*);
typedef long (*pipe_fn)(const char**,int,long*);
int main(int argc,char**argv){
    void *h=dlopen(argv[1],RTLD_NOW);
    if(!h){ fprintf(stderr,"residual dlopen-failed %s\n",dlerror()); return 1; }
    counter_fn cc=(counter_fn)dlsym(h,"cc_counter");
    store_fn vs=(store_fn)dlsym(h,"vmem_store");
    load_fn vl=(load_fn)dlsym(h,"vmem_load");
    pipe_fn ip=(pipe_fn)dlsym(h,"ipc_pipe");
    if(!cc||!vs||!vl||!ip){ fprintf(stderr,"residual counter-protocol-missing\n"); return 1; }
    long c1=vs("kernel","lsh-full.blnk",13);
    long c2=vs("note","tanuki-data",11);
    printf("stored kernel counter=%ld note counter=%ld\n",c1,c2);
    long oc,ob; const char *d=vl("note",c2,&oc,&ob);
    printf("loaded note counter=%ld bytes=%ld data=%s\n",oc,ob,d);
    d=vl("note",99,&oc,&ob);
    printf("stale: %s counter=%ld\n",d?"ok":"residual stale-counter",oc);
    const char *addrs[]={"kernel","note"};
    long counters[]={c1,c2};
    printf("ipc_pipe status counter=%ld\n",ip(addrs,2,counters));
    static char big[10000]; memset(big,'x',sizeof big);
    struct timespec a,b;
    clock_gettime(CLOCK_MONOTONIC,&a);
    for(int i=0;i<100000;i++){ long k=vs("big",big,sizeof big); vl("big",k,&oc,&ob); }
    clock_gettime(CLOCK_MONOTONIC,&b);
    double ms=(b.tv_sec-a.tv_sec)*1e3+(b.tv_nsec-a.tv_nsec)/1e6;
    printf("vmem store+load 10000B: %.4f ms/call\n",ms/100000);
    clock_gettime(CLOCK_MONOTONIC,&a);
    for(int i=0;i<100000;i++) ip(addrs,2,counters);
    clock_gettime(CLOCK_MONOTONIC,&b);
    ms=(b.tv_sec-a.tv_sec)*1e3+(b.tv_nsec-a.tv_nsec)/1e6;
    printf("ipc_pipe 2 stages: %.4f ms/call\n",ms/100000);
    printf("generation=%ld\n",cc());
    return 0;
}
